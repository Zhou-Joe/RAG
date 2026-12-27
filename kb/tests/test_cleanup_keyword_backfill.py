"""Offline keyword backfill must not republish deleted Chroma rows."""
from contextlib import contextmanager
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.test import TestCase

from kb import keyword_index
from kb.folder_vectors import source_write
from kb.models import Document, DocumentCleanup
from kb.tests.test_document_cleanup import CleanupFixtures


class KeywordBackfillTests(CleanupFixtures, TestCase):
    def setUp(self):
        super().setUp()
        Document.objects.filter(pk=self.doc.pk).update(status="completed", md_content="indexed")
        store = self.enterContext(patch("kb.management.commands.keyword_backfill.kb_vectorstore"))
        self.fetch = store.return_value.__enter__.return_value._collection.get
        self.rows = {
            "ids": ["b", "a"], "documents": ["second", "first"],
            "metadatas": [{"source": self.doc.original_name}, {"source": self.doc.original_name}],
        }
        self.fetch.return_value = self.rows

    def backfill(self):
        errors = StringIO()
        call_command("keyword_backfill", kb=self.kb.slug, stdout=StringIO(), stderr=errors)
        return errors.getvalue()

    def test_preserves_ids_in_chroma_order_on_repeated_backfill(self):
        for _ in range(2):
            self.assertEqual(self.backfill(), "")
            rows = keyword_index.get_chunks(self.kb.slug, self.doc.original_name)
            self.assertEqual([(r["chunk_id"], r["text"]) for r in rows], [("b", "second"), ("a", "first")])

    def test_missing_ids_cannot_create_unowned_rows(self):
        self.rows["ids"] = ["b"]
        self.assertIn("ID", self.backfill())
        self.assertFalse(keyword_index.source_ids(self.kb.slug, self.doc.original_name))

    def test_deletion_while_waiting_for_lock_skips_rebuild(self):
        @contextmanager
        def after_delete(slug):
            self.remove()
            with source_write(slug):
                yield

        with patch("kb.management.commands.keyword_backfill.source_write", after_delete):
            self.backfill()
        self.fetch.assert_not_called()

    def test_deletion_during_chroma_read_does_not_restore_rows(self):
        def delete_and_return_stale_rows(**kwargs):
            self.remove()
            return self.rows

        self.fetch.side_effect = delete_and_return_stale_rows
        self.assertEqual(self.backfill(), "")
        self.fetch.assert_called_once()
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())
        self.assertFalse(keyword_index.source_ids(self.kb.slug, self.doc.original_name))

    def test_pending_cleanup_prevents_whole_library_clear(self):
        self.assertEqual(self.backfill(), "")
        DocumentCleanup.objects.create(document_id=uuid4(), kb_slug=self.kb.slug, source="other.txt")
        self.assertIn("待清理", self.backfill())
        self.fetch.assert_called_once()
        self.assertEqual(keyword_index.source_ids(self.kb.slug, self.doc.original_name), {"a", "b"})
