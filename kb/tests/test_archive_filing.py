"""The register files a complete document with at most two model requests."""
import json
from unittest.mock import patch

from kb import archive, archive_reader
from kb.models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document
from kb.provenance import persist_content_list
from kb.tests import test_archive as a
from kb.tests.pdf_samples import build_pdf


class QuickFilingTests(a.RegisterCase):
    def setUp(self):
        super().setUp()
        self.enable(registry="on")
        self.extract = self.enterContext(patch("kb.pdf_reports.extract_report", side_effect=AssertionError))
        self.drawing = self.enterContext(patch("kb.drawing_reader.recognise", side_effect=AssertionError))

    def package(self, *, extra=None, count=90):
        bodies = {1: "# Submittal\nProject No. GP-33\nProject: North Wing\nSupplier: Acme\n" + "cover " * 40,
                  6: "# Supplier catalog\nVendor marketing literature",
                  70: "# Generic quality test reports\nLAB-EXAMPLE"}
        bodies.update(extra or {})
        body = [bodies.get(n, "unrelated marketing " * 250) for n in range(1, count+1)]
        doc = self.upload("package.pdf", "\n".join(body), raw=build_pdf([{} for _ in body]))
        persist_content_list(doc.pk, [{"page_idx": n, "type": "text", "text": text} for n, text in enumerate(body)])
        return doc

    def run_file(self, doc, expected):
        self.assertTrue(archive.run_next())
        self.assertEqual(self.ai.call_count, expected)
        self.extract.assert_not_called()
        self.drawing.assert_not_called()
        return ArchiveRecord.objects.get(document=doc, status="ready")

    def test_outline_and_front_file_90_pages_in_one_request_then_update(self):
        doc = self.package()
        self.assertGreater(len(doc.md_content), 400000)
        self.compared({**self.reply("North Wing", fields={"供应商": "Acme"}),
                       "preview_fields": {"手册名称": "Submittal", "版本": "Hidden value from another row"}})
        with patch.object(archive_reader, "llm_settings", return_value={"vision": True}):
            item = self.run_file(doc, 1)
        self.assertEqual(item.result["registry"]["calls"], 1)
        row = item.projects.get()
        self.assertEqual((row.code, row.fields), ("GP-33", {"供应商": "Acme"}))
        self.assertEqual(item.result["sections"][0]["fields"], {"手册名称": "Submittal"})
        prompt, payload = self.calls[0]
        self.assertEqual(prompt, archive_reader.PROJECT)
        self.assertEqual(payload["page_count"], 90)
        self.assertEqual([s["page"] for s in payload["outline"]], [1, 6, 70])
        self.assertEqual([p["page"] for p in payload["pages"]], [1, 2, 3, 4, 5])
        self.assertFalse(self.ai.call_args.kwargs["images"])
        self.assertLess(len(json.dumps(payload, ensure_ascii=False)) + len(prompt), 16000)
        self.assertNotIn("LAB-EXAMPLE", str(payload))
        self.ai.reset_mock()
        self.compared(self.reply("North Wing", match=row.pk, row={"材料": "螺栓 ASTM A325"}))
        second = self.upload("addendum.txt", "Project No. GP-33\n螺栓 ASTM A325")
        self.assertEqual(self.run_file(second, 1).projects.get().pk, row.pk)
        row.refresh_from_db()
        self.assertEqual(row.fields, {"供应商": "Acme", "材料": "螺栓 ASTM A325"})
        self.assertEqual(ArchiveProject.objects.count(), 1)
        self.assertEqual(archive.queue_incremental(Document.objects.all(), ArchivePolicy.objects.get(kb=self.kb)), (0, 0))

    def test_request_an_original_once_and_complete_filing(self):
        doc = self.package(extra={83: "Acme Shanghai"})
        self.compared({"need_pages": [83]}, {**self.reply("North Wing", fields={"Supplier": "Acme Shanghai"}),
                                              "page": 83, "quote": "Acme Shanghai"})
        with patch.object(archive_reader, "llm_settings", return_value={"vision": True}):
            item = self.run_file(doc, 2)
        self.assertEqual(item.projects.get().fields, {"Supplier": "Acme Shanghai"})
        self.assertNotIn("Acme Shanghai", str(self.calls[0][1]))
        self.assertEqual(self.calls[1][1]["pages"][-1], {"page": 83, "text": "Acme Shanghai"})
        self.assertEqual([n for n, _ in self.ai.call_args.kwargs["images"]], ["83"])

    def test_unlocked_fields_can_change_without_page_quote_or_approval(self):
        self.compared(self.reply("Rail", fields={"供应商": ["Acme", "Bid"], "地点": "Old", "旧字段": "Legacy",
                                                  "保留": "Keep", "版本": "A", "工期": "2026"}))
        row = self.run_file(self.upload(), 1).projects.get()
        self.assertEqual(self.client.post(self.url, {"action": "project", "project": row.pk,
                                                     "locks_present": "1", "locked": ["保留", "name"]}).status_code, 302)
        self.ai.reset_mock()
        self.compared({"facts": {"name": "Rail"}, "match": str(row.pk),
                       "row": {"fields": {"合同": "2026-A"}, "replace": {"地点": "North", "版本": [None, {}]},
                               "remove": {"供应商": ["Acme"]}, "delete": ["旧字段", "保留", None], "rename": "Other"}})
        doc = self.upload("amendment.txt", "Project No. GP-33\nNew filing")
        item = self.run_file(doc, 1)
        self.assertNotIn("_edit", item.result["registry"])
        self.assertEqual(self.calls[0][1]["register"][0]["locked"], ["name", "保留"])
        row.refresh_from_db()
        self.assertEqual(row.name, "Rail")
        self.assertEqual(row.fields, {"供应商": ["Bid"], "地点": "North", "保留": "Keep", "版本": "A",
                                      "工期": "2026", "合同": "2026-A"})
        changes = row.changes.get(document_id=doc.pk).changes
        self.assertEqual({c["field"] for c in changes}, {"供应商", "旧字段", "地点", "合同"})
        page = self.client.get(self.url, {"project": row.pk})
        self.assertContains(page, "AI 字段变更记录")
        self.assertContains(page, "Old → North")
        self.assertContains(page, "Legacy → —")
        self.assertContains(page, "amendment.txt")

    def test_save_and_lock_are_independent_and_legacy_lock_is_preserved(self):
        row = archive.project_for(self.kb, "Central", "GP-33")
        row.fields, row.locked = {"地点": "A"}, ["地点"]
        row.save()
        form = {"action": "project", "project": row.pk, "fields": "地点 = B\n供应商 = ACME"}
        self.assertEqual(self.client.post(self.url, form).status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.locked, ["地点"])
        self.assertEqual(row.fields, {"地点": "B", "供应商": "ACME"})
        form["locks_present"] = "1"
        for keys, expected in [(["供应商", "code", "unknown"], ["code", "供应商"]), ([], [])]:
            self.assertEqual(self.client.post(self.url, {**form, "locked": keys}).status_code, 302)
            row.refresh_from_db()
            self.assertEqual(row.locked, expected)
        reply = self.reply("Central", match=row.pk)
        reply["row"].update(rename="Central Station", replace={"供应商": ["XYZ", "DEF"]}, delete="地点")
        self.compared(reply)
        self.run_file(self.upload(), 1)
        row.refresh_from_db()
        self.assertEqual((row.name, row.fields), ("Central Station", {"供应商": ["XYZ", "DEF"]}))

    def test_lock_and_edit_while_model_is_running_win(self):
        row = archive.project_for(self.kb, "Central", "GP-33")
        row.fields = {"地点": "A", "状态": "Open", "版本": "A"}
        row.save()

        def change(*args, **kwargs):
            ArchiveProject.objects.filter(pk=row.pk).update(locked=["地点"], fields={**row.fields, "状态": "Closed"})
            return {"facts": {}, "match": row.pk, "row": {"replace": {"版本": "B"}, "delete": ["地点", "状态"]}}

        self.ai.side_effect = change
        self.run_file(self.upload(), 1)
        row.refresh_from_db()
        self.assertEqual(row.fields, {"地点": "A", "状态": "Closed", "版本": "B"})

    def test_lookup_tolerates_optional_arguments_and_localized_kinds(self):
        self.compared(self.reply("Rail"))
        self.run_file(self.upload(), 1)
        lookup = a.lookup_tool(a.KnowledgeBase.objects.all(), lambda k: True, a.RagSelection(lambda k: True, [], []))
        for kind in ("手册", "Manuals", None):
            self.assertTrue(json.loads(lookup("ref", None, kind, "0"))["records"])
        self.assertIn("error", json.loads(lookup("ref", "", "unknown", None)))
        self.assertIn("error", json.loads(lookup("ref", "", [], "invalid")))

    def test_page_followup_is_also_the_last_chance_to_verify(self):
        row = archive.project_for(self.kb, "North Wing")
        doc = self.package()
        self.compared({"need_pages": [2]}, self.reply("North Wing", candidate=row.pk, correct={"Area": "bad"}))
        item = self.run_file(doc, 2)
        self.assertTrue(item.result["registry"]["pending_evidence"])
        self.assertFalse(item.projects.exists())
        row.refresh_from_db()
        self.assertFalse(row.fields)

    def test_invalid_and_repeated_page_requests_never_loop(self):
        for request, count in [([10000], 1), ([True], 1), ([2, 3, 4, 5], 2), ([2], 2)]:
            with self.subTest(request=request):
                self.ai.reset_mock()
                self.compared({"need_pages": request}, {"need_pages": [3]})
                item = self.run_file(self.package(count=8), count)
                self.assertTrue(item.result["registry"]["pending_evidence"])
                self.assertFalse(item.projects.exists())

    def test_unpaginated_ocr_can_request_late_scans_and_ignore_bad_page_numbers(self):
        doc = self.upload("scans.pdf", "Project No. GP-33", raw=build_pdf([{} for _ in range(8)]))
        index = {"nodes": [], "units": [{"page": None, "text": "Project No. GP-33"}]}
        self.compared({"need_pages": [999, "8", 8, None]}, self.reply("Rail"))
        with patch.object(archive_reader, "document_index", return_value=index), \
                patch.object(archive_reader, "llm_settings", return_value={"vision": True}):
            item = self.run_file(doc, 2)
        self.assertEqual(self.calls[0][1]["page_count"], 8)
        self.assertEqual([n for n, _ in self.ai.call_args.kwargs["images"]], ["8"])
        self.assertEqual(item.projects.get().code, "GP-33")

    def test_late_project_in_generic_section_is_not_dropped(self):
        # A second document bound behind the first opens with its own heading and prints its own ID.
        doc = self.package(extra={89: "text " * 2000 + "\n# Second submittal\nProject No. GP-77\n" + "tail " * 2000})
        a1 = archive.project_for(self.kb, "First", "GP-33")
        a2 = archive.project_for(self.kb, "Second", "GP-77")
        item = self.run_file(doc, 0)
        self.assertEqual(set(item.projects.all()), {a1, a2})

    def test_an_id_on_every_sheet_counts_far_inside_a_file(self):
        doc = self.package(extra={p: "DWG NO. X-1\nSCALE: 1:100\nProject No. GP-77\n" for p in (60, 61, 62)})
        a1 = archive.project_for(self.kb, "First", "GP-33")
        a2 = archive.project_for(self.kb, "Second", "GP-77")
        item = self.run_file(doc, 0)
        self.assertEqual(set(item.projects.all()), {a1, a2})

    def test_what_a_manufacturers_report_prints_for_its_own_project_is_not_the_documents(self):
        # A laboratory numbers a product test like a project. That is not the project of the file.
        doc = self.package(extra={80: "Test report number 11-L\nProject number OTHER-9\nPrepared for: Acme Inc.\n"
                                     + "rows " * 300})
        self.compared(self.reply("North Wing", fields={"供应商": "Acme"}))
        item = self.run_file(doc, 1)
        self.assertEqual([row.code for row in item.projects.all()], ["GP-33"])

    def test_names_on_a_cover_do_not_hold_a_file_that_serves_one_project(self):
        # A submittal cover names the programme next to the project of the file. Neither is a printed ID.
        doc = self.package(extra={1: "# Submittal\nProject: SDR - OC1 - BOH / Infrastructure / Parking\n"
                                     "项目名称：North Wing\n" + "cover " * 40})
        first = archive.project_for(self.kb, "North Wing")
        self.compared(self.reply("North Wing", match=first.pk))
        item = self.run_file(doc, 1)
        self.assertEqual(list(item.projects.all()), [first])

    def test_a_date_in_a_generic_section_reaches_the_model(self):
        # A period of the project is often printed far from any project label: on a revision record.
        doc = self.package(extra={80: "rows " * 300 + "\nDate: 2013-08\n" + "rows " * 300})
        self.compared(self.reply("North Wing", fields={"项目工期": "2013-08"}))
        with patch.object(archive_reader, "llm_settings", return_value={"vision": False}):
            self.run_file(doc, 1)
        pages = {page["page"]: page["text"] for page in self.calls[0][1]["pages"]}
        self.assertIn(80, pages)
        self.assertIn("Date: 2013-08", pages[80])

    def test_no_directory_uses_numbered_thumbnails_in_same_call(self):
        doc = self.package(count=24, extra={p: "Scan" for p in range(1, 25)})
        self.compared(self.reply("North Wing"))
        with patch.object(archive_reader, "llm_settings", return_value={"vision": True}):
            self.run_file(doc, 1)
        images = self.ai.call_args.kwargs["images"]
        self.assertEqual(len(images), 4)
        self.assertTrue(images[-1][0].endswith("24"))

    def test_selected_deep_read_retains_filing_and_does_not_repeat_comparison(self):
        doc = self.upload()
        self.compared(self.reply("North Wing"))
        first = self.run_file(doc, 1)
        project = first.projects.get()
        self.extract.side_effect = None
        self.extract.return_value = {"values": {"手册名称": "Operations"}}
        self.ai.reset_mock()
        self.assertEqual(self.client.post(self.url, {"action": "deep", "document": doc.pk}).status_code, 302)
        self.assertTrue(archive.run_next())
        first.refresh_from_db()
        self.assertEqual(first.status, "ready")
        self.assertEqual(first.projects.get(), project)
        self.assertNotIn("quick", first.result)
        self.assertEqual(first.result["sections"][0]["fields"]["手册名称"], "Operations")
        self.assertEqual(first.result["registry"]["project"], project.pk)
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(self.ai.call_args.args[0], archive_reader.CLASSIFY)
