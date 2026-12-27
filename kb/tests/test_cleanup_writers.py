"""Writer completion, retries and rollback with real commits in a temporary store."""
from io import StringIO
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from unittest import skipUnless
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.db import OperationalError, transaction
from django.db.models import QuerySet
from django.test import TransactionTestCase

from kb import ingestion, keyword_index, maintenance, pipeline, retriever
from kb.document_bulk_delete import delete_documents
from kb.document_cleanup import document_work, run_cleanup
from kb.document_controls import set_enabled
from kb.document_outline import document_index
from kb.models import Document, DocumentCleanup
from kb.provenance import _meta_dir
from kb.tests.test_document_cleanup import CleanupFixtures


class PausedRebuildTests(CleanupFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"FOS_INGESTION_WORKER": "0"}))
        self.doc.file_type = "pdf"
        self.doc.status = Document.Status.COMPLETED
        self.doc.md_content = "secret deleted content"
        self.doc.chunk_count = 1
        self.doc.save()
        self.seed_indexes()
        model = Mock(chunk_size=4)
        model.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
        self.enterContext(patch("kb.pipeline._embeddings", return_value=model))
        self.enterContext(patch("kb.pipeline.embedding_settings", return_value={
            "model": "fixture", "base_url": "http://localhost/v1", "dimensions": 2, "api_key": "",
        }))
        self.request = {"id": "rebuild", "action": "reindex_library", "kb": self.kb.slug, "ocr": False}

    def assert_searchable(self):
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.chunk_count), ("completed", 1))
        with pipeline.closing_chroma(pipeline.chroma_client(self.kb.slug)) as client:
            col = client.get_collection(pipeline._chroma_collection_name(self.kb.slug), embedding_function=None)
            self.assertEqual(col.count(), 1)
        rows = keyword_index.get_chunks(self.kb.slug, self.doc.original_name)
        self.assertEqual([row["text"] for row in rows], [self.doc.md_content])

    def test_pause_during_backfill_ocr_keeps_existing_indexes(self):
        def pause(*args):
            set_enabled(self.user, self.kb, self.doc.pk, False)
            return "text", {}, []

        with patch("kb.management.commands.backfill_doc_images.run_ocr_with_images", side_effect=pause):
            call_command("backfill_doc_images", kb=self.kb.slug, reindex=True, stdout=StringIO())
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.resume_status), ("disabled", "completed"))
        set_enabled(self.user, self.kb, self.doc.pk, True)
        self.assert_searchable()

    def test_pause_after_backfill_purge_requeues_and_restores_both_indexes(self):
        delete = retriever.delete_doc_vectors

        def pause_after_delete(*args):
            deleted = delete(*args)
            set_enabled(self.user, self.kb, self.doc.pk, False)
            return deleted

        with patch("kb.management.commands.backfill_doc_images.run_ocr_with_images", return_value=("text", {}, [])), \
                patch("kb.retriever.delete_doc_vectors", side_effect=pause_after_delete), \
                patch("kb.pipeline.run_indexing") as index:
            call_command("backfill_doc_images", kb=self.kb.slug, reindex=True, stdout=StringIO())
        index.assert_not_called()
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.chunk_count), ("disabled", 0))
        set_enabled(self.user, self.kb, self.doc.pk, True)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status, "pending")
        with patch("kb.document_outline.document_index"):
            self.assertTrue(ingestion.run_next())
        self.assert_searchable()

    def test_maintenance_does_not_overwrite_pause_with_failure(self):
        def pause(*args, **kwargs):
            set_enabled(self.user, self.kb, self.doc.pk, False)
            raise RuntimeError("late embedding failure")

        with patch("kb.pipeline.run_indexing", side_effect=pause):
            outcome = maintenance.run_request(self.request)
        self.assertEqual((outcome["state"], outcome["failed"], outcome["chunks"]), ("done", 0, 0))
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.error_msg), ("disabled", ""))
        set_enabled(self.user, self.kb, self.doc.pk, True)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status, "pending")

    def test_maintenance_ocr_skips_a_document_paused_after_selection(self):
        def pause(*args):
            set_enabled(self.user, self.kb, self.doc.pk, False)

        with patch("kb.provenance.load_content_list", side_effect=pause):
            outcome = maintenance.run_request({**self.request, "ocr": "all"})
        self.assertEqual((outcome["state"], outcome["requeued"]), ("done", 0))
        self.doc.refresh_from_db()
        self.assertEqual((self.doc.status, self.doc.resume_status), ("disabled", "completed"))
        set_enabled(self.user, self.kb, self.doc.pk, True)
        self.assert_searchable()


class CleanupWriterTests(CleanupFixtures, TransactionTestCase):
    def test_transient_database_lock_retries_before_starting_an_index_job(self):
        with patch.object(QuerySet, "exists", side_effect=[OperationalError("database table is locked"), True]), \
                patch("kb.pipeline._run_indexing", return_value=2) as write, \
                patch("kb.document_cleanup.run_cleanup"):
            count = pipeline.run_indexing("text", self.kb.slug, self.doc.original_name, doc_id=self.doc.pk)
        self.assertEqual(count, 2)
        write.assert_called_once()

    def test_lock_failure_never_allows_a_writer_through(self):
        # Django's Windows locking API can return False even in blocking mode.
        with patch("kb.document_cleanup.locks.lock", return_value=False), \
                patch("kb.pipeline.run_ocr_with_images") as parser, patch("kb.pipeline._run_indexing") as index:
            with self.assertRaises(OSError):
                pipeline.process_document(doc_id=self.doc.pk)
            with self.assertRaises(OSError):
                pipeline.run_indexing("text", self.kb.slug, self.doc.original_name, doc_id=self.doc.pk)
            pipeline._finish_document(self.doc, "text", [], monotonic(), monotonic())
        parser.assert_not_called()
        index.assert_not_called()
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status, Document.Status.FAILED)

    def test_queued_worker_cannot_consume_rolled_back_deletion(self):
        with patch("kb.retriever.delete_doc_vectors") as delete_indexes:
            with self.assertRaises(RuntimeError), transaction.atomic():
                delete_documents(self.user, self.kb, [self.doc.pk])
                pipeline.process_document(self.doc.pk)
                raise RuntimeError("cancel deletion")
        self.assertTrue(Path(self.doc.file.path).exists())
        self.assertTrue(Document.objects.filter(pk=self.doc.pk).exists())
        self.assertFalse(DocumentCleanup.objects.exists())
        delete_indexes.assert_not_called()

    def test_writer_exit_in_a_broken_transaction_does_not_read_or_delete(self):
        with patch("kb.document_cleanup.run_cleanup") as clean:
            with transaction.atomic():
                with document_work(self.doc.pk) as live:
                    self.assertTrue(live)
                    transaction.set_rollback(True)
            clean.assert_not_called()

    def test_nested_writers_release_once_and_cleanup_errors_do_not_fail_the_job(self):
        with patch("kb.document_cleanup.run_cleanup", side_effect=OSError("retry later")) as clean, \
                self.assertLogs("django.db.backends.base", level="ERROR"):
            with document_work(self.doc.pk):
                with document_work(self.doc.pk):
                    pass
                clean.assert_not_called()
        clean.assert_called_once()

    def test_stale_outline_reader_cannot_recreate_deleted_directory(self):
        self.doc.md_content = "# Stale\nText"
        self.remove()
        document_index(self.doc)
        self.assertFalse(_meta_dir(self.doc.pk).exists())

    def test_pdf_backfill_finishing_after_deletion_leaves_no_images(self):
        Document.objects.filter(pk=self.doc.pk).update(file_type="pdf", status="completed", md_content="text")

        def late_pages(*args):
            self.remove()
            return "text", {"a" * 32 + ".jpg": "YWJj"}, None

        with patch("kb.management.commands.backfill_doc_images.run_ocr_with_images", side_effect=late_pages):
            call_command("backfill_doc_images", kb=self.kb.slug, stdout=StringIO())
        self.assertFalse(pipeline.doc_image_dir(self.doc.pk).exists())
        self.assertIsNotNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)

    def test_page_embedding_defers_cleanup_until_the_background_writer_exits(self):
        Document.objects.filter(pk=self.doc.pk).update(file_type="pdf", status="completed", page_embed=True)
        started, release, finished = (Event() for _ in range(3))

        def track_thread(function):
            def run():
                try:
                    function()
                finally:
                    finished.set()
            return run

        def late_page(*args):
            started.set()
            release.wait(10)
            directory = _meta_dir(self.doc.pk)
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "late-page").write_bytes(b"page")
            return 0

        with patch("kb.personal_services.scoped_worker", side_effect=track_thread), \
                patch("kb.provenance.load_content_list", return_value=[{"page_idx": 0}]), \
                patch("kb.pipeline._chroma_writer"), patch("kb.pipeline._index_page_chunks", side_effect=late_page):
            pipeline._page_embed_async(str(self.doc.pk))
            try:
                self.assertTrue(started.wait(5))
                self.remove()
                self.assertIsNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)
            finally:
                release.set()
                self.assertTrue(finished.wait(5))
        self.assertIsNotNone(DocumentCleanup.objects.get(pk=self.doc.pk).completed_at)
        self.assertFalse(_meta_dir(self.doc.pk).exists())

    def test_busy_cleanup_cannot_prevent_ingestion(self):
        started, release, processed, stop = (Event() for _ in range(4))

        def drain():
            started.set()
            release.wait(5)

        def ingest(lane):
            if started.wait(3):
                processed.set()
            return False

        with patch("kb.document_cleanup.drain", side_effect=drain), patch("kb.ingestion.run_next", side_effect=ingest):
            worker = Thread(target=ingestion._loop, args=(stop,), daemon=True)
            worker.start()
            try:
                self.assertTrue(processed.wait(4))
            finally:
                stop.set()
                release.set()
                ingestion._wake.set()
                worker.join(5)
        self.assertFalse(worker.is_alive())

    @skipUnless(os.name == "nt", "requires native Windows file sharing semantics")
    def test_open_original_is_retried_after_windows_releases_the_file(self):
        path = Path(self.doc.file.path)
        with path.open("rb") as reader:
            self.remove()
            self.assertTrue(reader.read())
            job = DocumentCleanup.objects.get(pk=self.doc.pk)
            self.assertIsNone(job.completed_at)
            self.assertIn("WinError 32", job.last_error)
        self.assertTrue(run_cleanup(job.pk))
        self.assertFalse(path.exists())
