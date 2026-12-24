import json
from unittest.mock import patch

from django.urls import reverse

from kb import archive, archive_tracker, chat_scope, tracker
from kb.models import ArchiveProject, ArchiveRecord, Document, DrawingSheet, KbTracker, KnowledgeBase, TrackerRow
from kb.report_sources import readable_tracker_rows
from kb.tests.test_archive import RegisterCase
from kb.tracker_query import TrackerQuery
from kb.views import _editable_tracker_rows


class ProjectTrackerTests(RegisterCase):
    def setUp(self):
        super().setUp()
        self.enable(registry="on")
        self.tracker_url = reverse("kb:tracker", args=[self.kb.slug])
        self.query = TrackerQuery(lambda kb: True, source_libraries=KnowledgeBase.objects.all())

    def file(self, name, project=None):
        self.compared(self.reply("Phase one", match=project and project.pk, fields={"施工方": "Acme"}))
        doc = self.upload(name, "Project No. GP-33\nPhase one")
        self.assertTrue(archive.run_next())
        return doc

    def test_one_row_two_documents_with_chat_report_and_reassignment(self):
        first = self.file("one.txt")
        project = ArchiveProject.objects.get()
        row = TrackerRow.objects.get()
        self.assertEqual(row.item.project, project)
        second = self.file("two.txt", project)
        self.assertFalse(archive.run_next())
        row.refresh_from_db()
        self.assertEqual(TrackerRow.objects.count(), 1)
        self.assertEqual(row.values['施工方'], 'Acme')
        self.assertEqual(row.values["文档数"], "2")
        self.assertEqual(row.details.count(), 2)
        self.assertEqual(self.query.lookup(kb_slug="ref", query="Acme")["total_matched"], 1)
        self.assertEqual(self.query.lookup(kb_slug="ref", subtable="归档文档")["total_matched"], 2)
        self.assertEqual(readable_tracker_rows(row.tracker, self.owner).get(), row)
        api = reverse("kb:tracker_kb_data", args=["ref"])
        source_data = self.client.get(api, {"kind": "record", "row": row.pk}).json()
        self.assertCountEqual([s["name"] for s in source_data["sources"]], ["one.txt", "two.txt"])
        self.assertContains(self.client.get(self.tracker_url), "two.txt")
        scope = chat_scope.resolve(self.owner, "ref", row.pk)
        self.assertCountEqual(scope.documents(self.owner), [first, second])
        self.assertTrue(chat_scope.contains_source(self.owner, row.pk, first))
        self.client.post(self.url, {"action": "move", "document": second.pk, "name": "New"})
        row.refresh_from_db()
        self.assertEqual(row.values["文档数"], "1")
        self.assertEqual(row.details.count(), 1)
        self.assertNotIn("two.txt", str(row.values))
        self.assertFalse(chat_scope.contains_source(self.owner, row.pk, second))
        self.assertEqual(TrackerRow.objects.count(), 2)
        Document.objects.filter(pk=second.pk).update(status="disabled")
        # Durable sources are checked even after reassignment.
        self.assertFalse(_editable_tracker_rows(row.tracker, self.kb, self.owner).exists())
        self.assertFalse(readable_tracker_rows(row.tracker, self.owner).exists())
        self.assertEqual(self.query.lookup(kb_slug="ref")["total_matched"], 0)

    def test_extra_fields_extracted_once_per_changed_source_with_no_review(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "项目编号"}, {"label": "施工方"}, {"label": "合同额"},
            {"label": "检验项", "type": "subtable", "auto": True, "fields": []}])
        first = self.file("one.txt")
        row = table.rows.get()
        self.assertEqual(row.status, "pending")
        with patch("kb.tracker._llm_invoke", return_value='{"合同额":"120","检验项":[{"结果":"A"}]}') as llm:
            self.assertTrue(archive.run_next())
            self.assertFalse(tracker.run_extraction(first.pk))
            archive_tracker.sync(self.kb)
            self.assertFalse(archive.run_next())
            self.assertEqual(llm.call_count, 1)
        row.refresh_from_db()
        self.assertEqual(row.values["合同额"], "120")
        self.assertEqual(row.status, "done")
        self.assertEqual(row.details.count(), 1)
        project = row.item.project
        row.field_sources["合同额"] = None
        row.values["合同额"] = "125"
        row.save()
        self.file("two.txt", project)
        with patch("kb.tracker._llm_invoke", return_value='{"合同额":"130","检验项":[{"结果":"B"}]}') as llm:
            self.assertTrue(archive.run_next())
            self.assertFalse(archive.run_next())
            self.assertEqual(llm.call_count, 1)
        row.refresh_from_db()
        self.assertEqual((row.status, row.values["合同额"]), ("done", "125"))
        self.assertEqual(json.loads(row.values["检验项"]), [{"结果":"A"}, {"结果":"B"}])
        self.assertEqual(row.details.count(), 2)
        self.assertEqual(table.rows.count(), 1)

    def test_editor_syncs_project_and_reset_preserves_legacy_rows(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True)
        first = self.file("one.txt")
        old = TrackerRow.objects.create(tracker=table, document=first, values={"旧": "值"}, status="done")
        project = ArchiveProject.objects.get()
        response = self.client.post(self.url, {"action": "project", "project": project.pk,
            "name": "Renamed", "fields": "施工方 = Baker", "locked": "施工方"}, HTTP_X_ARCHIVE_ACTION="1")
        self.assertTrue(response.json()["ok"])
        row = _editable_tracker_rows(table, self.kb, self.owner).get()
        self.assertEqual((row.item.name, row.values["施工方"]), ("Renamed", "Baker"))
        self.assertEqual(self.client.post(self.tracker_url, {"action": "row_delete", "row_id": row.pk},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 409)
        self.assertEqual(self.client.post(self.url, {"action": "reset"}).status_code, 302)
        self.assertFalse(table.rows.filter(item__project__isnull=False).exists())
        self.assertTrue(ArchiveRecord.objects.filter(document=first).exists())
        self.enable()
        self.assertEqual(_editable_tracker_rows(table, self.kb, self.owner).get(), old)

    def test_pre_read_reused_and_shared_files_do_not_mix_project_specific_values(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"结论"}])
        doc = self.file("one.txt")
        ArchiveRecord.objects.filter(document=doc).update(result={"sections":[{"fields":{"结论":"合格"}}]})
        archive_tracker.sync(self.kb)
        self.assertEqual(table.rows.get().values["结论"], "合格")
        self.client.post(self.url, {"action":"link", "document":doc.pk, "name":"Second"})
        self.assertEqual(table.rows.count(), 2)
        self.assertTrue(all(row.values["结论"] == "" for row in table.rows.all()))
        self.assertFalse(archive.run_next())

    def test_disabled_tracker_is_not_reenabled(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=False)
        self.file("one.txt")
        table.refresh_from_db()
        self.assertFalse(table.enabled)
        self.assertFalse(table.rows.exists())
        with self.captureOnCommitCallbacks(execute=True):
            table.set_enabled(True)
        self.assertEqual(table.rows.get().values["文档数"], "1")

    def test_drawing_parts_use_the_linked_reading_and_keep_distinct_items(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "图号"}, {"label": "BOM", "type": "subtable", "auto": True, "fields": []}])
        doc = self.file("one.txt")
        sheet = DrawingSheet.objects.create(document=doc, page=1, data={
            "title": {"drawing": "0350-52-0001"},
            "bom": [{"item": str(i), "qty": "1", "description": "bolt"} for i in range(1, 9)]})
        doc.archive_record.sheets.add(sheet)
        archive_tracker.sync(self.kb)
        archive_tracker.sync(self.kb)
        self.assertFalse(archive.run_next())
        row = table.rows.get()
        self.assertEqual(row.values["图号"], "0350-52-0001")
        self.assertEqual(row.details.count(), 8)
        self.assertEqual(self.query.lookup(kb_slug="ref", subtable="BOM")["total_matched"], 8)

    def test_removing_a_manual_source_removes_its_detail(self):
        first = self.upload("one.txt")
        second = self.upload("two.txt")
        self.client.post(self.url, {"action": "move", "document": [first.pk, second.pk], "name": "Contract"})
        row = TrackerRow.objects.get()
        self.assertEqual(row.details.count(), 2)
        with self.captureOnCommitCallbacks(execute=True):
            second.delete()
        row.refresh_from_db()
        self.assertEqual(row.values["文档数"], "1")
        self.assertEqual(row.details.count(), 1)
        self.assertNotIn("two.txt", row.values["归档文档"])

    def test_retry_failed_custom_extraction_and_recovery(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "合同号"}])
        self.file("one.txt")
        with patch("kb.tracker._llm_invoke", side_effect=ValueError("bad reply")), self.assertLogs("kb.archive_tracker"):
            archive.run_next()
        row = table.rows.get()
        self.assertEqual(row.status, "failed")
        self.client.post(self.tracker_url, {"action": "row_retry", "row_id": row.pk})
        ArchiveRecord.objects.filter(tracker_state="pending").update(tracker_state="running")
        archive.recover()
        with patch("kb.tracker._llm_invoke", return_value='{"合同号":"C-1"}'):
            self.assertTrue(archive.run_next())
        row.refresh_from_db()
        self.assertEqual((row.status, row.values["合同号"]), ("done", "C-1"))
