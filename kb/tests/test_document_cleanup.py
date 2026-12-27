"""Deletion failure/restart and deterministic interleavings; no external OCR/embedding API."""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from langchain_core.documents import Document as Chunk

from kb import keyword_index, pipeline, retriever
from kb.document_bulk_delete import delete_documents
from kb.models import Document, KnowledgeBase
from kb.provenance import _meta_dir


class CleanupFixtures:
    captureOnCommitCallbacks = TestCase.captureOnCommitCallbacks

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md",
                                           CHROMA_ROOT=root / "chroma"))
        self.user = get_user_model().objects.create_user("cleanup-owner")
        self.kb = KnowledgeBase.objects.create(slug="cleanup", name="cleanup", visibility="individual",
                                               created_by=self.user)
        self.doc = Document(kb=self.kb, original_name="manual.txt", file_type="txt", status="pending")
        self.doc.file.save("manual.txt", ContentFile(b"secret deleted content"))
        self.enterContext(patch("kb.tracker.run_extraction_async"))
        self.enterContext(patch("kb.descriptions.enqueue_import"))

    def remove(self):
        with self.captureOnCommitCallbacks(execute=True):
            delete_documents(self.user, self.kb, [self.doc.pk])

    def seed_indexes(self):
        with pipeline.closing_chroma(pipeline.chroma_client(self.kb.slug)) as client:
            collection = client.get_or_create_collection(pipeline._chroma_collection_name(self.kb.slug),
                                                         embedding_function=None)
            collection.upsert(ids=["orphan"], documents=["secret deleted content"], embeddings=[[1., 0.]],
                              metadatas=[{"source": self.doc.original_name, "section": ""}])
        keyword_index.add_chunks(self.kb.slug, [Chunk(page_content="secret deleted content",
                                 metadata={"source": self.doc.original_name})], ids=["orphan"], strict=True)


class DocumentCleanupTests(CleanupFixtures, TestCase):
    def test_failed_index_deletion_never_returns_removed_text_in_search_or_fetch(self):
        Document.objects.filter(pk=self.doc.pk).update(status="completed")
        self.seed_indexes()
        with patch("kb.retriever.delete_doc_vectors", return_value=False):
            self.remove()
        store = SimpleNamespace(_collection=SimpleNamespace(get=lambda **kw: {
            "ids": ["orphan"], "documents": ["secret deleted content"],
            "metadatas": [{"source": self.doc.original_name}]}))
        with patch("kb.retriever.get_kb_vectorstore", return_value=store):
            self.assertEqual(retriever.fetch_doc(self.kb.slug, self.doc.original_name), [])
        with patch("kb.retriever._merge_graph"):
            self.assertEqual(retriever.search(self.kb.slug, "secret", rerank_enabled=False, skip_vector=True), [])

    def test_windows_storage_sharing_violation_is_persisted_and_retried(self):
        from kb.document_cleanup import drain
        from kb.models import DocumentCleanup
        stored = Document._meta.get_field("file").storage
        with patch.object(stored, "delete", side_effect=PermissionError(13, "[WinError 32] file in use")):
            self.remove()
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertIsNone(job.completed_at)
        self.assertEqual(job.attempts, 1)
        self.assertIn("WinError 32", job.last_error)
        self.assertTrue(Path(self.doc.file.path).exists())
        DocumentCleanup.objects.filter(pk=job.pk).update(next_attempt_at=timezone.now())
        self.assertEqual(drain(), 1)
        job.refresh_from_db()
        self.assertIsNotNone(job.completed_at)
        self.assertFalse(Path(self.doc.file.path).exists())
        self.assertEqual(drain(), 0)

    def test_directory_error_and_false_index_result_remain_retryable(self):
        from kb.document_cleanup import run_cleanup
        from kb.models import DocumentCleanup
        directory = _meta_dir(self.doc.pk)
        directory.mkdir(parents=True)
        (directory / "content_list.json").write_text("[]")
        with patch("kb.retriever.delete_doc_vectors", return_value=False):
            self.remove()
        self.assertFalse(directory.exists())
        directory.mkdir(parents=True)
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertIsNone(job.completed_at)
        with patch("kb.document_cleanup._rmtree", side_effect=PermissionError("locked directory")):
            self.assertFalse(run_cleanup(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.attempts, 2)
        self.assertIn("locked directory", job.last_error)
        self.assertTrue(directory.exists())
        self.assertTrue(run_cleanup(job.pk))
        self.assertFalse(directory.exists())

    def test_restart_replays_job_even_if_process_died_before_commit_callback(self):
        from kb.document_cleanup import drain
        from kb.models import DocumentCleanup
        self.seed_indexes()
        # No callback executes: simulate process death after commit, before cleanup.
        with self.captureOnCommitCallbacks(execute=False):
            delete_documents(self.user, self.kb, [self.doc.pk])
        self.assertTrue(Path(self.doc.file.path).exists())
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())
        self.assertEqual(drain(), 1)
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertIsNotNone(job.completed_at)
        self.assertEqual((job.chunk_hashes, job.chunk_ids), ([], []))
        self.assertFalse(Path(self.doc.file.path).exists())
        self.assertEqual(keyword_index.search(self.kb.slug, "secret"), [])

    def test_outer_rollback_leaves_no_outbox_and_performs_no_cleanup(self):
        from kb.models import DocumentCleanup
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                delete_documents(self.user, self.kb, [self.doc.pk])
                raise RuntimeError("rollback")
        self.assertFalse(DocumentCleanup.objects.exists())
        self.assertTrue(Document.objects.filter(pk=self.doc.pk).exists())
        self.assertTrue(Path(self.doc.file.path).exists())

    def test_shared_name_quarantined_until_cleanup_and_sibling_original_retained(self):
        from kb.document_cleanup import run_cleanup
        from kb.deletion_visibility import visible_results
        from kb.models import DocumentCleanup
        Document.objects.filter(pk=self.doc.pk).update(md_content="deleted text")
        sibling = Document.objects.create(kb=self.kb, original_name=self.doc.original_name, file=self.doc.file.name,
                                          file_type="txt", status="completed", md_content="retained text")
        with patch("kb.document_cleanup._shared_indexes", side_effect=OSError("Chroma unavailable")):
            self.remove()
        row = {"source": sibling.original_name, "kb_slug": self.kb.slug, "doc_id": str(sibling.pk)}
        self.assertEqual(visible_results([row]), [])
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertEqual(visible_results([row]), [row])
        self.assertTrue(Path(sibling.file.path).exists())
        self.assertEqual(DocumentCleanup.objects.get(pk=self.doc.pk).chunk_hashes, [])

    def test_delete_during_rerank_is_rechecked_before_return(self):
        Document.objects.filter(pk=self.doc.pk).update(status="completed")
        rows = [{"source": self.doc.original_name, "text": text, "section": "", "chunk_id": text}
                for text in ("first", "second")]
        def rerank(*args, **kwargs):
            self.remove()
            return [{"index": 0, "relevance_score": 1}]
        with patch("kb.keyword_index.search", return_value=rows), patch("kb.retriever._merge_graph"), \
                patch("kb.rerank.rerank_settings", return_value={"enabled": True}), \
                patch("kb.rerank.rerank", side_effect=rerank):
            self.assertEqual(retriever.search(self.kb.slug, "secret", skip_vector=True), [])
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())

    def test_active_writer_file_lock_defers_cleanup_and_releases_on_exit(self):
        from kb.document_cleanup import document_lock, run_cleanup
        from kb.models import DocumentCleanup
        entered, release = Event(), Event()
        def writer():
            with document_lock(self.doc.pk):
                entered.set()
                release.wait(10)
        thread = Thread(target=writer)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            self.remove()
            self.assertIsNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)
            self.assertTrue(Path(self.doc.file.path).exists())
        finally:
            release.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(run_cleanup(self.doc.pk))

    def test_process_crash_releases_writer_lock_for_durable_retry(self):
        from kb.document_cleanup import run_cleanup
        script = """
import sys
from django.conf import settings
settings.configure(DATA_DIR=sys.argv[1])
from kb.document_cleanup import document_lock
with document_lock(sys.argv[2]):
    print('locked', flush=True)
    sys.stdin.read()
"""
        child = subprocess.Popen([sys.executable, "-c", script, str(settings.DATA_DIR), str(self.doc.pk)],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            self.remove()
            self.assertFalse(run_cleanup(self.doc.pk))
        finally:
            child.kill()
            child.communicate(timeout=5)
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertFalse(Path(self.doc.file.path).exists())

    def test_missing_collection_cannot_hide_unassignable_same_name_keyword_rows(self):
        from kb.document_cleanup import run_cleanup
        from kb.deletion_visibility import visible_results
        from kb.models import DocumentCleanup
        self.seed_indexes()
        sibling = Document.objects.create(kb=self.kb, original_name=self.doc.original_name,
                                          md_content="retained", status="completed")
        retriever.reset_kb_collection(self.kb.slug)
        self.remove()
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertIsNone(job.completed_at)
        self.assertIn("ambiguous", job.last_error)
        self.assertEqual(visible_results([{"source": sibling.original_name}], self.kb.slug), [])
        # An administrator's index rebuild resolves the legacy identity ambiguity.
        keyword_index.delete_doc(self.kb.slug, self.doc.original_name)
        self.assertTrue(run_cleanup(job.pk))

    def test_citation_cache_and_candidate_selection_recheck_pending_same_name_cleanup(self):
        from kb.publication import completed_document
        from kb.rag_selection import RagSelection
        sibling = Document.objects.create(kb=self.kb, original_name=self.doc.original_name,
                                          md_content="retained", status="completed")
        cache = {}
        self.assertIsNotNone(completed_document(sibling.pk, cache))
        with patch("kb.document_cleanup._shared_indexes", side_effect=OSError("locked")):
            self.remove()
        self.assertIsNone(completed_document(sibling.pk, cache))
        selection = RagSelection(allowed=lambda kb: True, evidence=[], citations=[])
        row = {"doc_id": str(sibling.pk), "source": sibling.original_name}
        self.assertIsNone(selection._document(row, [self.kb.slug]))


class CleanupRaceTests(CleanupFixtures, TransactionTestCase):
    def test_ocr_finishing_after_delete_does_not_leave_images_or_metadata(self):
        # Delete at the OCR response boundary, then allow the parser's file writes.
        def ocr(*args, **kwargs):
            self.remove()
            return "late OCR", {}, [{"type": "text", "text": "late OCR", "page_idx": 0}]

        def images(pk, data):
            folder = pipeline.doc_image_dir(pk)
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "late.jpg").write_bytes(b"late image")
            return 1

        with patch("kb.pipeline.run_ocr_with_images", side_effect=ocr), \
                patch("kb.pipeline.save_doc_images", side_effect=images), \
                patch("kb.pipeline.run_indexing") as indexing:
            pipeline.process_document(str(self.doc.pk))
        indexing.assert_not_called()
        self.assertFalse(pipeline.doc_image_dir(self.doc.pk).exists())
        self.assertFalse(_meta_dir(self.doc.pk).exists())
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())

    def test_late_vector_writer_is_cleaned_after_publication_is_rejected(self):
        from kb.models import DocumentCleanup
        def index(*args, **kwargs):
            self.remove()
            self.assertIsNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)
            self.seed_indexes()  # Model a remote embedding response returning after deletion.
            return 1
        Document.objects.filter(pk=self.doc.pk).update(md_content="secret deleted content")
        with patch("kb.pipeline.run_indexing", side_effect=index), patch("kb.document_outline.document_index"):
            pipeline.process_document(str(self.doc.pk))
        self.assertIsNotNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)
        with pipeline.closing_chroma(pipeline.chroma_client(self.kb.slug)) as client:
            self.assertEqual(client.get_collection(pipeline._chroma_collection_name(self.kb.slug)).count(), 0)
        self.assertEqual(keyword_index.search(self.kb.slug, "secret"), [])
        # Work submitted to a lane before deletion must not start afterward.
        with patch("kb.pipeline.run_indexing") as index:
            pipeline._finish_document(self.doc, "late", None, monotonic(), monotonic())
        index.assert_not_called()
