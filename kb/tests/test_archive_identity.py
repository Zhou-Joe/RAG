"""Django probes for project identity and OCR. Uses synthetic files, the real
archive worker, an isolated test DB and deterministic model replies.
"""
from kb import archive, archive_reader
from kb.models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document
from kb.provenance import persist_content_list
from kb.tests import test_archive as fixtures
from kb.tests.pdf_samples import build_pdf


class IdentityFilingTests(fixtures.RegisterCase):
    def setUp(self):
        super().setUp()
        self.enable(registry="on")

    def row(self, name="North Wing", code="PRJ-1001", **fields):
        row = archive.project_for(self.kb, name, code)
        if fields:
            row.fields = fields
            row.save()
        return row

    def file(self, pages, reply=None, *, second=None, callback=None, filename="record.pdf"):
        reply = reply or self.reply("North Wing")
        for result in (reply, second):
            if result and "facts" in result:
                result.update(page=None, quote="", reason="")
        self.compared(reply, second or {})
        answer = self.ai.side_effect
        if callback or second:
            def intercept(prompt, data, **kw):
                if callback and prompt == archive_reader.PROJECT:
                    callback()
                if second and prompt == archive_reader.archive_matching.VERIFY:
                    self.calls.append((prompt, data))
                    return second
                return answer(prompt, data, **kw)
            self.ai.side_effect = intercept
        doc = self.upload(filename, "\n".join(pages), raw=build_pdf([{} for _ in pages]))
        persist_content_list(doc.pk, [{"page_idx": i, "type": "text", "text": t} for i, t in enumerate(pages)])
        self.assertTrue(archive.run_next())
        result = ArchiveRecord.objects.get(document=doc, status="ready")
        self.assertNotIn("error", result.result["registry"])
        self.assertLessEqual(len(self.calls), 2)
        return result

    def ids(self, item):
        return set(item.projects.values_list("code", flat=True))

    def test_catalog_example_drawing_cannot_supply_the_project_of_a_submittal(self):
        main = self.row("North Wing", "GP-33")
        self.row("Old job", "LAB-99")
        item = self.file(["# Submittal\nProject: North Wing\nProject No. GP-33",
                          "# Product catalog\nSample drawings",
                          "Drawing No. EX-7\nSCALE: 1:50\nProject No. LAB-99"],
                         {**self.reply("North Wing", match=main.pk), "reference_codes": ["LAB-99"]})
        self.assertEqual(self.ids(item), {main.code}, f"rows={self.ids(item)}, calls={len(self.calls)}")

    def test_catalog_example_cannot_override_correct_model_choice_without_main_number(self):
        main = self.row("North Wing", "GP-33")
        self.row("Old job", "LAB-99")
        item = self.file(["# Submittal\nProject: North Wing\nSite: East Gate",
                          "# Product catalog\nExample installations",
                          "Drawing No. EX-7\nSCALE: 1:50\nProject No. LAB-99"],
                         self.reply("North Wing", match=main.pk))
        self.assertEqual(self.ids(item), {main.code}, f"rows={self.ids(item)}, calls={len(self.calls)}")

    def test_prose_mention_of_test_report_must_not_cut_off_cover(self):
        main = self.row("North Wing", "GP-33")
        item = self.file(["# Material Submittal\nPlease submit the test report with each delivery.\n"
                          "Project No. GP-33\nProject: North Wing\nContract No. CW-754"], self.reply(""))
        self.assertTrue("CW-754" in str(self.calls[0][1]["pages"]) and self.ids(item) == {main.code},
                        f"input={self.calls[0][1]['pages']}, rows={self.ids(item)}")

    def test_standalone_certificate_still_allows_other_project_clues(self):
        main = self.row("North Wing", "GP-33", 合同号="CW-754")
        item = self.file(["# Material Certificate\nProject No. LAB-111\nContract No. CW-754\nSite: East Gate"],
                         self.reply(""))
        pages = self.calls[0][1]["pages"]
        self.assertIn("CW-754", str(pages))
        self.assertNotIn("LAB-111", str(pages))
        self.assertEqual(item.projects.get(), main)

    def test_neighbour_id_and_substring_dont_authorize_edit(self):
        original = self.row(Owner="Keep")
        answer = self.reply("North Wing Annex", match=original.pk)
        answer["facts"]["code"] = "PRJ-1002"
        answer["row"]["delete"] = ["Owner"]
        item = self.file(["# Submittal\nProject No. PRJ-1002\nProject: North Wing Annex"], answer)
        original.refresh_from_db()
        self.assertEqual(original.fields["Owner"], "Keep")
        self.assertEqual(self.ids(item), {"PRJ-1002"})
        self.assertEqual(item.projects.get().name, "North Wing Annex")

    def test_number_itself_is_not_independent_contract_evidence(self):
        original = self.row("Old facility", "SDL-610-00-01", 合同号="610")
        item = self.file(["Project No. SDL-610-00-02"], self.reply("", match=original.pk))
        self.assertFalse(item.projects.exists(),
                         f"rows={self.ids(item)}, match={item.result['registry'].get('ocr_match')}")

    def test_two_genuine_codes_auto_link_when_the_other_row_appears(self):
        one = self.row()
        item = self.file(["# Submittal A\nProject No. PRJ-1001",
                          "# Submittal B\nProject No. PRJ-1002"],
                         {**self.reply(""), "multiple_projects": True})
        self.assertFalse(item.projects.exists())
        self.assertEqual(item.result["registry"]["filed_by_kind"], item.kind)
        two = self.row("South Wing", "PRJ-1002")
        archive.retry_related(two)
        self.assertTrue(archive.run_next(), f"registry={item.result['registry']}, hint={item.result['suggestion']}")
        self.assertEqual(self.ids(item), {one.code, two.code})

    def test_printed_code_marked_unreadable_should_not_become_the_permanent_id(self):
        target = self.row("North Wing", "", 合同编号="CW-810")
        reply = {**self.reply("North Wing", match=target.pk), "unreadable_code": True}
        item = self.file(["Project No. SD-6X\nProject: North Wing\nContract No. CW-810"], reply)
        self.assertEqual(item.projects.get().pk, target.pk)
        target.refresh_from_db()
        self.assertFalse(target.code, f"unreadable became {target.code}")

    def test_model_rejecting_exact_cover_code_cannot_authorize_an_unrelated_delete(self):
        main = self.row("North Wing", "GP-33")
        other = self.row("South Wing", "GP-88", Owner="Keep")
        answer = {**self.reply("North Wing", match=other.pk), "reference_codes": ["GP-33"]}
        answer["row"]["delete"] = ["Owner"]
        item = self.file(["# Material Submittal\nProject No. GP-33\nProject: North Wing"], answer)
        other.refresh_from_db()
        self.assertTrue(other.fields.get("Owner") == "Keep" and not item.projects.filter(pk=other.pk).exists(),
                        f"rows={self.ids(item)}, wrong row now {other.fields}")

    def test_followup_does_not_forget_first_call_reference_codes(self):
        main = self.row("North Wing", "GP-33")
        self.row("Former Factory", "EX-303")
        item = self.file(["Project: North Wing\n客户此前委托的项目编号：EX-303", "Site: East Gate"],
                         {"need_pages": [2], "reference_codes": ["EX-303"]},
                         second=self.reply("North Wing", match=main.pk))
        self.assertEqual(self.ids(item), {main.code},
                         f"rows={self.ids(item)}, second call reference_codes={self.calls[-1][1].get('reference_codes')}")
        self.assertEqual(self.calls[-1][1]["reference_codes"], ["EX-303"])

    def test_corroborating_values_removed_during_inference_must_be_rechecked(self):
        original = self.row("Original name", "IFP-2030", 合同号="CW-754", 施工地点="East Gate", Owner="Keep")
        def change():
            ArchiveProject.objects.filter(pk=original.pk).update(fields={"合同号": "ZZ-918", "施工地点": "South", "Owner": "Keep"})
        answer = self.reply("", match=original.pk)
        answer["row"]["delete"] = ["Owner"]
        item = self.file(["Project No. IFP-2O30\nContract No. CW-754\nSite: East Gate"], answer, callback=change)
        original.refresh_from_db()
        self.assertTrue(original.fields.get("Owner") == "Keep" and not item.projects.exists(),
                        f"fields={original.fields}, match={item.result['registry'].get('ocr_match')}")

    def test_notes_header_is_not_a_project_code(self):
        main = self.row("North Wing", "GP-33")
        item = self.file(["# Submittal\nProject No. GP-33\nProject Notes 2024\nProject: North Wing"],
                         self.reply("North Wing", match=main.pk))
        self.assertEqual(self.ids(item), {main.code}, f"decision={item.result['registry']}")

    def test_same_contract_cannot_overrule_explicit_package_mismatch(self):
        row = self.row("North Wing", "IFP-2030", 合同号="CW-754", 标段="A")
        item = self.file(["Project No. IFP-2O30\nContract No. CW-754\n标段：B"],
                         self.reply("North Wing", match=row.pk, fields={"标段": "B"}))
        self.assertFalse(item.projects.exists())

    def test_noisy_number_plus_actual_contract_should_work(self):
        main = self.row("North Wing", "IFP-2030", 合同号="CW-754")
        item = self.file(["Project No. IFP-2O30\nContract No. CW-754"],
                         self.reply("", match=main.pk))
        self.assertEqual(self.ids(item), {main.code})

    def test_certificate_heading_on_first_page_should_not_beat_main_id(self):
        main = self.row("North Wing", "GP-33")
        self.row("Vendor", "LAB-99")
        item = self.file(["# Product certificate\nProject No. LAB-99", "# Submittal\nProject No. GP-33"],
                         self.reply("North Wing", match=main.pk))
        self.assertEqual(self.ids(item), {main.code})

    def test_ocr_and_matching_contract_stay_in_shortlist_among_overlapping_names(self):
        for i in range(12):
            self.row("Expansion", f"ZK-{i:02d}", Site="East Gate", Package=f"P-{i:02d}")
        target = self.row("North Wing", "IFP-2030", 合同号="CW-754")
        self.file(["Project No. IFP-2O30\nContract No. CW-754\nScope: Expansion at East Gate"], self.reply(""))
        codes = [p["code"] for p in self.calls[0][1]["register"]]
        self.assertIn(target.code, codes)

    def test_no_quote_or_page_needed_to_verify_a_noisy_contract_match(self):
        project = self.row("North Wing", "IFP-2030", 合同号="CW-754")
        item = self.file(["Project N0. IFP 2O30\nContract No. CW 754"],
                         self.reply("", candidate=project.pk), second={"action": "existing", "id": project.pk})
        self.assertEqual(item.projects.get(), project)
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(item.result["registry"]["quote"])
        self.assertNotIn("_ocr_evidence", item.result["registry"])

    def test_translated_fields_can_link_without_quoting_a_scan_but_not_delete(self):
        project = self.row("North Wing", "IFP-2030", 施工地点="东门", 业主="轨道公司", 检验方="Keep")
        answer = self.reply("", match=project.pk, fields={"Site": "东门", "Owner": "轨道公司"})
        answer["row"]["delete"] = ["检验方"]
        item = self.file(["Project No. IFP-2O30\nSite: East Gate\nClient: Rail Co."], answer)
        self.assertEqual(item.projects.get(), project)
        self.assertTrue(item.result["registry"]["link_only"])
        project.refresh_from_db()
        self.assertEqual(project.fields["检验方"], "Keep")

    def test_adjacent_id_with_contract_alone_can_link_but_not_edit(self):
        project = self.row(合同编号="CW-810", Owner="Keep")
        reply = self.reply("", match=project.pk)
        reply["row"]["delete"] = ["Owner"]
        item = self.file(["Project No. PRJ-1002\n合同编号：CW-810"], reply)
        self.assertEqual(item.projects.get(), project)
        self.assertTrue(item.result["registry"]["link_only"])
        project.refresh_from_db()
        self.assertEqual(project.fields["Owner"], "Keep")

    def test_unreadable_new_project_does_not_inherit_a_bad_code(self):
        answer = {**self.reply("South Wing"), "unreadable_code": True}
        answer["facts"]["code"] = "SD-6X"
        item = self.file(["Project No. SD-6X\nProject: South Wing"], answer)
        self.assertEqual(item.projects.get().name, "South Wing")
        self.assertEqual(item.projects.get().code, "")

    def test_catalog_repeated_sheets_never_force_links_even_with_complete_title_blocks(self):
        project = self.row("North Wing", "IFP-2030")
        self.row("Old Pavilion", "LAB-99")
        item = self.file(["# Submittal\nProject: North Wing", "# Supplier catalog",
                          "Drawing No. D-1\nProject No. LAB-99\nProject: Old Pavilion",
                          "Drawing No. D-2\nProject No. LAB-99\nProject: Old Pavilion"],
                         self.reply("North Wing", match=project.pk))
        self.assertEqual(item.projects.get(), project)
        self.assertEqual(self.calls[0][1]["code_mentions"][0]["context"], "catalog_drawing")

    def test_type_filing_searches_immediately_and_reopens_only_on_relevant_changes(self):
        import json
        from kb.archive_tools import lookup_tool
        from kb.models import KnowledgeBase
        from kb.rag_selection import RagSelection

        answer = {**self.reply(""), "kind": "certificate"}
        item = self.file(["# Material certificate\nContract No. CW-754"], answer)
        self.assertEqual(item.result["registry"]["filed_by_kind"], "certificate")
        self.assertNotIn("pending_evidence", item.result["registry"])
        self.assertFalse(item.projects.exists())
        self.assertFalse(item.result["warnings"])
        self.assertFalse(ArchiveProject.objects.exists())
        page = self.client.get(self.url, {"state": "by_kind", "kind": "certificate"})
        self.assertEqual(page.context["filed_by_kind"], 1)
        self.assertEqual(page.context["unfiled"], 0)
        self.assertContains(page, "record.pdf")
        self.assertNotContains(page, "等待新线索")
        lookup = lookup_tool(KnowledgeBase.objects.all(), lambda k: True, RagSelection(lambda k: True, [], []))
        self.assertEqual(json.loads(lookup("ref", kind="certificate"))["records"][0]["source"], "record.pdf")
        self.assertEqual(archive.queue_incremental(Document.objects.all(), ArchivePolicy.objects.get(kb=self.kb)), (0, 0))
        archive.retry_related(self.row("Other", "UN-45", 合同号="ZX-121"), signals=["📁 Folder"])
        self.assertFalse(archive.run_next())
        project = self.row(合同号="CW-754")
        self.compared(self.reply("", match=project.pk))
        archive.retry_related(project)
        self.assertTrue(archive.run_next())
        item.refresh_from_db()
        self.assertEqual(item.projects.get(), project)
        self.assertNotIn("filed_by_kind", item.result["registry"])
