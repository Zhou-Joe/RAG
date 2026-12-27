"""Indexing upgrades preserve search triggers, old documents and drawing aliases."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class IndexUpgradeTests(TransactionTestCase):
    def triggers(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='kb_document'")
            return dict(cursor.fetchall())

    def test_upgrade_keeps_document_triggers_and_populates_old_drawing_keys(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        before = [("kb", "0127_chatautomation_inline")]
        original = self.triggers()
        self.assertTrue(original)
        try:
            executor.migrate(before)
            self.assertEqual(self.triggers(), original)
            old = executor.loader.project_state(before).apps
            kb = old.get_model("kb", "KnowledgeBase").objects.create(name="Old", slug="old")
            doc = old.get_model("kb", "Document").objects.create(kb=kb, original_name="old.pdf", md_content="before")
            Sheet = old.get_model("kb", "DrawingSheet")
            Sheet.objects.bulk_create([
                Sheet(document=doc, page=p, data={"title": {"drawing": f"Y-{p}", "revision": "a", "article": "V-2"}})
                for p in range(1, 253)
            ])
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(self.triggers(), original)
        from kb.models import Document, DrawingSheet
        current = Document.objects.get(pk=doc.pk)
        self.assertEqual((current.md_content, current.media_revision, current.media_coverage, current.media_retry_at),
                         ("before", 0, {}, None))
        self.assertEqual(DrawingSheet.objects.filter(document=current, key_article="V2", key_revision="A").count(), 252)
        self.assertTrue(DrawingSheet.objects.filter(key_drawing="Y252", key_group="Y-252").exists())
