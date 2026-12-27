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
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 200)
        self.assertFalse(TrackerRow.objects.filter(pk=row.pk).exists())
        self.assertTrue(project.records.filter(document=first).exists())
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

    columns = ["文档名", "文档类型", "所属文件", "供应商", "摘要"]
    instruction = ("文档名，文档类型，所属文件，供应商，摘要\n"
                   "文档类型包含工程图纸，供应商资料，供货信息等，摘要只需要说明图纸的大概内容，"
                   "或者该供应商为这个项目提供了什么物料或者服务就行，30字以内")

    def configure(self, hint):
        request = {"action":"config_save", "fields_text":"项目名称\n项目编号\n文档数\n归档文档",
                   "subtable_specs": json.dumps([{"label":"归档文档", "auto": True, "instruction": hint}])}
        result = self.client.post(self.tracker_url, request, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(result.json()["ok"], result.content)

    def test_catalog_uses_new_instructions_exact_columns_and_stable_file_ids(self):
        first = self.file("A.pdf.txt")
        project = ArchiveProject.objects.get()
        second = self.file("B.pdf.txt", project)
        row = TrackerRow.objects.get()
        before = row.pk
        self.configure(self.instruction)
        row.refresh_from_db()
        self.assertEqual(row.status, "pending")
        expected = [{"_id": str(second.archive_record.pk), "文档名":"厂家介绍", "文档类型":"供应商资料",
                     "供应商":"Acme", "摘要":"供应螺栓", "所属文件":"wrong.pdf", "关键词":"多余列"},
                    {"_id": str(first.archive_record.pk), "文档名":"施工平面图", "文档类型":"工程图纸",
                     "摘要":"图纸" * 20}]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"归档文档": expected})) as llm:
            self.assertTrue(archive.run_next())
            self.assertFalse(archive.run_next())
            llm.assert_called_once()
            self.assertIn(self.instruction, llm.call_args.args[0])
            self.assertNotIn("历史列名", llm.call_args.args[0])
        row = TrackerRow.objects.get(pk=before)
        actual = json.loads(row.values["归档文档"])
        self.assertEqual(row.status, "done")
        self.assertEqual([c["label"] for c in row.tracker.fields[-1]["fields"]], self.columns)
        self.assertEqual([list(v) for v in actual], [self.columns]*2)
        self.assertEqual([v["所属文件"] for v in actual], ["A.pdf.txt", "B.pdf.txt"])
        self.assertEqual(actual[0]["文档类型"], "工程图纸")
        self.assertEqual(len(actual[0]["摘要"]), 30)
        self.assertEqual(actual[1]["供应商"], "Acme")
        self.assertEqual(row.details.count(), 2)
        self.assertEqual(self.query.lookup(kb_slug="ref", subtable="归档文档", query="螺栓")["total_matched"], 1)
        self.configure(self.instruction.replace("30字", "10字"))
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"归档文档": expected})) as llm:
            self.assertTrue(archive.run_next())
            self.assertIn("10字以内", llm.call_args.args[0])
        row.refresh_from_db()
        self.assertEqual(len(json.loads(row.values["归档文档"])[0]["摘要"]), 10)
        result = self.client.post(self.tracker_url, {"action":"rows_retry","row_ids":json.dumps([before])},
                                  HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(result.json()["retried"], 1)
        expected[1]["摘要"] = "最新图纸摘要"
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"归档文档":expected})):
            self.assertTrue(archive.run_next())
        row.refresh_from_db()
        self.assertEqual(json.loads(row.values["归档文档"])[0]["摘要"], "最新图纸摘要")

    def test_existing_hint_upgrades_even_without_resaving_and_bulk_delete_stays_deleted(self):
        first = self.file("one.txt")
        other = self.upload("two.txt")
        ArchiveRecord.objects.filter(document=other).update(status="ready", kind="manual")
        self.client.post(self.url, {"action":"move", "document":other.pk, "name":"Other"})
        table = KbTracker.objects.get()
        old = table.fields[-1]
        old.pop("archive_default")
        old["instruction"] = self.instruction
        old["fields"].append({"label":"关键词", "type":"text"})
        table.save()
        row = table.rows.get(item__name="Phase one")
        second = table.rows.exclude(pk=row.pk).get()
        result = self.client.post(self.tracker_url, {"action":"rows_retry", "row_ids":json.dumps([row.pk])},
                                  HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(result.json()["ok"])
        table.refresh_from_db()
        self.assertEqual([c["label"] for c in table.fields[-1]["fields"]], self.columns)
        second.refresh_from_db()
        self.assertEqual(second.status, "done")
        with patch("kb.tracker._llm_invoke", return_value='{"归档文档":[{"文档名":"资料","摘要":"设备"}]}'):
            self.assertTrue(archive.run_next())
        response = self.client.post(self.tracker_url, {"action":"rows_delete","row_ids":json.dumps([row.pk, second.pk])},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.json()["deleted"], 2)
        archive.recover()
        self.assertFalse(table.rows.exists())
        self.assertEqual(ArchiveProject.objects.count(), 2)
        self.assertEqual(Document.objects.filter(pk__in=[first.pk, other.pk]).count(), 2)
        self.assertTrue(ArchiveRecord.objects.get(document=first).projects.exists())
        self.client.post(self.tracker_url, {"action":"backfill"})
        self.assertEqual(table.rows.count(), 2)

    def test_large_catalog_matches_each_file_and_retries_only_missing_results(self):
        project = archive.project_for(self.kb, "PAB 项目行政楼")
        docs = Document.objects.bulk_create([
            Document(kb=self.kb, original_name=f"图纸{i}.pdf", file_type="pdf", status="completed",
                     md_content="图纸内容" * 2000) for i in range(200)])
        records = ArchiveRecord.objects.bulk_create([
            ArchiveRecord(document=doc, status="ready", kind="manual") for doc in docs])
        project.records.add(*records)
        archive_tracker.sync(self.kb)
        self.configure(self.instruction)
        calls = []

        def reply(prompt):
            files = json.loads(prompt.splitlines()[-1])
            calls.append(len(files))
            self.assertLessEqual(max(len(f["正文节选"]) for f in files), 1700)
            if len(calls) == 1:
                files = files[1:]  # One omitted file in the first response.
            return json.dumps({"归档文档": [{"_id": f["_id"], "明细": {"文档名": f["原文件名"][:-4],
                                         "文档类型": "工程图纸"}} for f in reversed(files)]})

        with patch("kb.tracker._llm_invoke", side_effect=reply):
            for _ in range(25):
                self.assertTrue(archive_tracker.run_next())
            self.assertFalse(archive_tracker.run_next())
        self.assertEqual(calls.count(8), 25)
        self.assertEqual(calls.count(1), 1)
        row = TrackerRow.objects.get()
        self.assertEqual(row.status, "done")
        self.assertEqual(row.details.count(), 200)
        entries = json.loads(row.values["归档文档"])
        self.assertCountEqual([e["所属文件"] for e in entries], [doc.original_name for doc in docs])
        for entry in entries:
            self.assertEqual(list(entry), self.columns)
            self.assertEqual(entry["文档名"] + ".pdf", entry["所属文件"])

    def test_in_flight_read_cannot_recreate_a_removed_tracker_row(self):
        doc = self.file("source.txt")
        project = ArchiveProject.objects.get()
        self.configure(self.instruction)
        row = TrackerRow.objects.get()

        def delete_during_read(prompt):
            response = self.client.post(self.tracker_url, {"action":"rows_delete","row_ids":json.dumps([row.pk])},
                                        HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertEqual(response.json()["deleted"], 1)
            return '{"归档文档":[{"摘要":"已抽取"}]}'

        with patch("kb.tracker._llm_invoke", side_effect=delete_during_read):
            self.assertTrue(archive_tracker.run_next())
        archive_tracker.sync(self.kb)
        self.assertFalse(TrackerRow.objects.exists())
        self.assertFalse(row.details.exists())
        project.refresh_from_db()
        self.assertEqual(project.fields["施工方"], "Acme")
        self.assertEqual(project.records.get().document, doc)
        self.assertTrue(doc.file.storage.exists(doc.file.name))

    def test_changing_instructions_during_extraction_invalidates_old_result(self):
        self.file("source.txt")
        self.configure(self.instruction)

        def update_during_read(prompt):
            self.configure(self.instruction.replace("30字", "15字"))
            return '{"归档文档":[{"摘要":"过期"}]}'

        with patch("kb.tracker._llm_invoke", side_effect=update_during_read):
            self.assertTrue(archive_tracker.run_next())
        row = TrackerRow.objects.get()
        self.assertEqual(row.status, "pending")
        self.assertNotIn("过期", row.values["归档文档"])
        with patch("kb.tracker._llm_invoke", return_value='{"归档文档":[{"摘要":"最新"}]}') as llm:
            self.assertTrue(archive_tracker.run_next())
            self.assertIn("15字", llm.call_args.args[0])
        row.refresh_from_db()
        self.assertEqual(row.status, "done")
        self.assertIn("最新", row.values["归档文档"])

    def test_bom_instructions_override_pre_read_but_use_it_as_evidence(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "BOM", "type": "subtable", "auto": True, "fields": [],
             "instruction": "项号、描述\n仅列出螺栓"}])
        doc = self.file("A.txt")
        sheet = DrawingSheet.objects.create(document=doc, page=1, data={
            "bom": [{"item": "1", "description": "bolt"}, {"item": "2", "description": "plate"}]})
        doc.archive_record.sheets.add(sheet)
        archive_tracker.sync(self.kb)
        with patch("kb.tracker._llm_invoke", return_value='{"BOM":[{"项号":"1","描述":"螺栓"}]}') as llm:
            self.assertTrue(archive.run_next())
            self.assertIn("仅列出螺栓", llm.call_args.args[0])
            self.assertIn("bolt", llm.call_args.args[0])
        self.assertEqual(json.loads(table.rows.get().values["BOM"]), [{"项号":"1","描述":"螺栓"}])

    def test_required_reference_is_used_for_project_amount_and_catalog(self):
        fields = [{"label":"项目编号"}, {"label":"合同额"}]
        tracker_obj = KbTracker.objects.create(kb=self.kb, enabled=True, fields=fields)
        lib = KnowledgeBase.objects.create(slug="contracts", name="Contracts", visibility="individual", created_by=self.owner)
        ref = KbTracker.objects.create(kb=lib, enabled=True, fields=fields)
        ref.rows.create(status="done", values={"项目编号":"GP-33", "合同额":"50000"})
        config = {"trackers":[str(lib.pk)], "source_notes":{"tracker:"+str(lib.pk):"按项目编号读取合同额"},
                  "instruction":"合同额仅使用 Contracts"}
        response = self.client.post(reverse("kb:tracker_reference_options")+"?target=ref",
                    data={"version":tracker_obj.reference_version,"config":config}, content_type="application/json")
        self.assertEqual(response.status_code, 200)
        query = {"calls":[{"tool":"query_tracker","source":"T1","filters":[{"field":"项目编号","value":"GP-33"}]}]}
        amount = {"calls":[{"tool":"save_record","updates":[{"field":"合同额","value":"50000"}]}]}
        catalog = {"calls":[{"tool":"save_record","updates":[{"field":"归档文档","value":[{"金额":"50000"}]}]}]}
        with patch("kb.tracker_record_research.invoke", side_effect=[query, amount, query, catalog]) as model:
            self.file("one.txt")
            self.assertTrue(archive.run_next())
            self.assertEqual(tracker_obj.rows.get().values["合同额"], "50000")
            self.assertIn("Contracts", str(model.call_args))
            tracker_obj.refresh_from_db()
            tracker_obj.fields = [{"label":"归档文档","type":"subtable","auto":True,"fields":[]}]
            tracker_obj.save()
            archive_tracker.sync(self.kb)
            self.assertTrue(archive.run_next())
            self.assertEqual(json.loads(tracker_obj.rows.get().values["归档文档"])[0]["金额"], "50000")

    def test_bom_merges_duplicate_items_and_preserves_variants_and_conflicts(self):
        table = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label":"BOM", "type":"subtable", "auto":True, "fields":[]}])
        doc = self.file("assembly.txt")
        items = [{"item":str(i), "qty":"1", "description":"bolt"} for i in range(1,9)]
        def attach(page, revision, rows):
            sheet = DrawingSheet.objects.create(document=doc, page=page, data={
                "title":{"drawing":"D-1","revision":revision,"sheet":str(page)}, "bom":rows})
            doc.archive_record.sheets.add(sheet)
        attach(1, "A", items)
        attach(2, "A", items)
        archive_tracker.sync(self.kb)
        rows = json.loads(table.rows.get().values["BOM"])
        self.assertEqual(len(rows), 8)
        self.assertTrue(all(r["页码"] == "1、2" for r in rows))
        result = self.query.lookup(kb_slug="ref", subtable="BOM", metrics=[{"op":"sum","field":"数量","as":"qty"}])
        self.assertEqual(result["groups"][0]["metrics"]["qty"], 8)
        attach(3, "A", [{**items[0], "qty":"3"}, {"item":"9","qty":"4"}])
        attach(4, "B", items[:1])
        archive_tracker.sync(self.kb)
        rows = json.loads(table.rows.get().values["BOM"])
        self.assertEqual(len(rows), 11)
        conflicts = [row for row in rows if row.get("项号冲突") == "是"]
        self.assertEqual({row["候选数量"] for row in conflicts}, {"1","3"})
        self.assertTrue(all(not row.get("数量") for row in conflicts))
        self.assertEqual(sum(row["来源版本"] == "B" for row in rows), 1)
