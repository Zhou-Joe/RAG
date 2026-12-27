"""Writer completion, retries and rollback with real commits in a temporary store."""
from io import StringIO
import os
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.db import OperationalError, transaction
from django.db.models import QuerySet
from django.test import TransactionTestCase

from kb import ingestion, pipeline
from kb.document_bulk_delete import delete_documents
from kb.document_cleanup import document_work, run_cleanup
from kb.document_outline import document_index
from kb.models import Document, DocumentCleanup
from kb.provenance import _meta_dir
from kb.tests.test_document_cleanup import CleanupFixtures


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
