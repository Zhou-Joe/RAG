"""Mixed reference archives keep the original file, tracker and evidence boundaries intact."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import archive, archive_reader, drawing_catalog, drawing_reader, pipeline
from kb.archive_tools import lookup_tool
from kb.drawing_tools import direct_tools
from kb.models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document, KbTracker, KnowledgeBase, TrackerItem
from kb.publication import validate_sources, visible_citations
from kb.rag_selection import RagSelection
from kb.tests.pdf_samples import build_pdf


class ArchiveCase(TestCase):
    """A reference library whose model replies all come from one fake."""

    def setUp(self):
        path = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=path, DATA_DIR=Path(path)))
        self.owner = get_user_model().objects.create_user("curator")
        self.other = get_user_model().objects.create_user("other")
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="Reference", slug="ref", purpose="documents", is_folder=True,
                                               visibility="individual", created_by=self.owner)
        self.url = reverse("kb:archive", args=["ref"])
        self.manage = reverse("kb:manage_detail", args=["ref"])
        self.enterContext(patch("kb.ingestion.start"))
        self.enterContext(patch("kb.archive_reader.llm_settings", return_value={"vision": False}))
        self.enterContext(patch("kb.pdf_reports.invoke_json", return_value={"values": {"手册名称": "Operations"}}))
        self.ai = self.enterContext(patch("kb.tracker_sheets.invoke", return_value={
            "pages": [{"page": 1, "kind": "manual"}], "code": "GP-33", "reason": "Printed on cover"}))

    def enable(self, **extra):
        response = self.client.post(self.url, {"action": "settings", "enabled": "on", "suggest": "on",
                                                "pre_read": "on", **extra})
        self.assertEqual(response.status_code, 302)

    def upload(self, name="operation.txt", text="Project No. GP-33\nOperations", raw=None):
        response = self.client.post(self.manage, {
            "file": SimpleUploadedFile(name, raw or text.encode()), "relative_path": "Folder/" + name,
        }, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        doc = Document.objects.get(pk=response.json()["doc_id"])
        doc.md_content = text
        doc.status = "completed"
        doc.save()
        archive.document_ready(doc)
        return doc


class ArchiveTests(ArchiveCase):
    def test_opt_in_history_and_real_publish_hook(self):
        doc = self.upload()
        self.assertFalse(ArchiveRecord.objects.exists())
        self.assertContains(self.client.get(self.manage), self.url)
        self.assertContains(self.client.get(self.url), "自动识别文档类型")
        self.enable()
        self.assertFalse(ArchiveRecord.objects.exists())
        self.assertEqual(self.client.post(self.url, {"action": "history", "scope": "unread"}).status_code, 302)
        with patch("kb.pipeline.run_ocr_with_images", side_effect=AssertionError("no OCR")), \
             patch("kb.pipeline.run_indexing", side_effect=AssertionError("no reindex")):
            self.assertTrue(archive.run_next())
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(record.status, "ready")
        self.assertTrue(record.result["suggestion"]["exact"])
        self.assertFalse(record.projects.exists())
        self.assertContains(self.client.get(self.url, {"state": "review"}), "GP-33")
        self.assertContains(self.client.get(self.url), "Operations")
        Document.objects.filter(pk=doc.pk).update(status="pending")
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.tracker.run_extraction_async"):
            pipeline.process_document(doc.pk)
        record.refresh_from_db()
        self.assertEqual(record.status, "pending")

    def test_project_links_manual_lock_and_scope(self):
        self.enable(auto_file="on")
        doc = self.upload()
        archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(record.source_path, "Folder/operation.txt")
        self.assertEqual(record.projects.get().name, "GP-33")
        self.assertEqual(self.client.post(self.url, {"action": "link", "document": doc.pk, "name": "Other"}).status_code, 302)
        self.assertEqual(record.projects.count(), 2)
        target = record.projects.get(name="Other")
        self.assertContains(self.client.get(self.url, {"project": target.pk}), "operation.txt")
        response = self.client.post(self.url, {"action": "move", "document": doc.pk, "project": target.pk})
        self.assertEqual(response.status_code, 302)
        self.client.post(self.url, {"action": "history", "scope": "all"})
        archive.run_next()
        self.assertEqual(record.projects.get(), target)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"action": "clear", "document": doc.pk}).status_code, 404)
        self.assertEqual(record.projects.get(), target)

    def test_conflicts_and_unsupported_ids_do_not_auto_file(self):
        self.enable(auto_file="on")
        a = self.upload("multi.txt", "Project No: GP-33\nProject ID GP-55")
        b = self.upload("GP-33.txt", "WO GP-33 / unit T1")
        for doc in [a, b]:
            self.assertTrue(archive.run_next())
            self.assertFalse(doc.archive_record.projects.exists())
            self.assertFalse(doc.archive_record.result["suggestion"].get("exact"))
        self.assertFalse(archive.run_next())
        self.assertEqual(self.client.post(self.url, {"action": "accept", "document": a.pk}).status_code, 400)

    def test_approval_requires_current_suggestion(self):
        self.enable()
        doc = self.upload()
        archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        data = {"action": "accept", "document": doc.pk, str(doc.pk): "old"}
        self.assertEqual(self.client.post(self.url, data).status_code, 400)
        data[str(doc.pk)] = record.updated_at.isoformat()
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(record.projects.get().name, "GP-33")
        self.assertEqual(self.client.post(self.url, data).status_code, 400)

    def test_appendix_drawings_keep_ocr_and_corrected_values(self):
        self.enable()
        self.ai.return_value = {"pages": [{"page": p, "kind": "drawing" if p > 1 else "manual"}
                                          for p in (1, 2, 3)]}
        raw = build_pdf([{"text": [(10, 20, f"Page {p}", 15)]} for p in (1, 2, 3)])
        doc = self.upload("mixed.pdf", raw=raw)
        readings = [drawing_reader.normalise({"kind": "assembly", "title": {
            "drawing": "X-14", "revision": "B", "sheet": f"{p}/2"}, "bom": [{"item": "2", "qty": "3"}]})
                    for p in (1, 2)]
        with patch("kb.drawing_reader.recognise", side_effect=readings) as reader:
            archive.run_next()
            self.assertEqual(reader.call_count, 2)
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(record.kind, "mixed")
        self.assertEqual(record.result["sections"][0]["page"], 1)
        self.assertEqual(list(record.sheets.values_list("page", flat=True)), [2, 3])
        register = self.client.get(reverse("kb:drawings", args=["ref"]))
        self.assertEqual(register.context["count"], 1)
        self.assertEqual(register.context["page_count"], 2)
        selection = RagSelection(lambda k: True, [], [])
        bom = direct_tools(KnowledgeBase.objects.all(), lambda k: [doc.kb.slug], lambda k: True, selection, "ref")[1]
        data = json.loads(bom("X-14"))
        self.assertEqual(data["versions"][0]["bom_items"], 1)
        self.assertEqual(len(data["versions"][0]["bom"][0]["sources"]), 2)
        self.assertTrue(validate_sources(selection.evidence, self.owner.pk))
        self.assertTrue(visible_citations(selection.citations, self.owner))
        sheet = record.sheets.first()
        response = self.client.post(reverse("kb:drawing_review", args=["ref", sheet.pk]), {
            "action": "correct", "path": "title.drawing", "drawing": "X-15", "version": sheet.updated_at.isoformat()})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(validate_sources(selection.evidence, self.owner.pk))
        self.assertFalse(visible_citations(selection.citations, self.owner))
        doc.refresh_from_db()
        self.assertIn("Operations", doc.md_content)
        self.assertEqual(doc.status, "completed")
        self.assertEqual(self.client.post(self.url, {"action": "correct", "document": doc.pk,
                                                     "kind": "manual", "drawing_pages": "4"}).status_code, 400)
        self.client.post(self.url, {"action": "correct", "document": doc.pk, "kind": "manual", "drawing_pages": "2"})
        archive.run_next()
        self.assertEqual(record.sheets.get().data["title"]["drawing"], "X-15")
        self.assertEqual(drawing_catalog.available(self.kb.children.all()).count(), 1)
        self.assertEqual(doc.drawing_sheets.count(), 2)

    def test_pre_read_tool_rejects_stale_content_and_permission_changes(self):
        self.enable(auto_file="on")
        doc = self.upload()
        archive.run_next()
        selected = RagSelection(lambda k: True, [], [])
        tool = lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selected)
        result = json.loads(tool("ref", query="GP-33", kind="manual"))
        self.assertEqual(result["records"][0]["reading"]["fields"]["手册名称"], "Operations")
        self.assertTrue(validate_sources(selected.evidence, self.owner.pk))
        self.assertFalse(validate_sources(selected.evidence, self.other.pk))
        self.client.post(self.url, {"action": "move", "document": doc.pk, "name": "New"})
        self.assertFalse(validate_sources(selected.evidence, self.owner.pk))
        Document.objects.filter(pk=doc.pk).update(status="disabled")
        self.assertEqual(json.loads(tool("ref"))["records"], [])
        self.assertNotContains(self.client.get(self.url), "operation.txt")

    def test_disabled_pre_read_and_recovery(self):
        self.client.post(self.url, {"action": "settings", "enabled": "on"})
        doc = self.upload()
        with patch("kb.pdf_reports.extract_report", side_effect=AssertionError("no deep reads")):
            archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(record.result["sections"], [])
        self.assertNotIn("suggestion", record.result)
        self.assertEqual(record.kind, "manual")
        archive.queue(Document.objects.filter(pk=doc.pk))
        with patch("kb.archive_reader.analyze", side_effect=ValueError("failed")), self.assertLogs("kb.archive"):
            archive.run_next()
        record.refresh_from_db()
        self.assertEqual(record.status, "failed")
        doc.refresh_from_db()
        self.assertEqual(doc.status, "completed")
        self.client.post(self.url, {"action": "retry", "document": doc.pk})
        self.client.post(self.url, {"action": "settings"})
        self.assertFalse(archive.run_next())

    def test_report_boundaries_and_pages(self):
        self.enable()
        self.ai.return_value = {"pages": [{"page": 1, "kind": "inspection"}], "multiple_reports": True}
        doc = self.upload("reports.txt", "Test report 101\nTest report 102")
        with patch("kb.pdf_reports._detect", return_value=[0, 1]), \
             patch("kb.pdf_reports.invoke_json", side_effect=[{"values": {"报告编号": i}} for i in (101, 102)]):
            archive.run_next()
        sections = ArchiveRecord.objects.get(document=doc).result["sections"]
        self.assertEqual([s["fields"]["报告编号"] for s in sections], ["101", "102"])
        self.assertEqual(archive_reader.parse_pages("2, 5-7", 7), {2, 5, 6, 7})
        for invalid in ["0", "2-1", "1,99999999", "1-a"]:
            with self.assertRaises(ValueError):
                archive_reader.parse_pages(invalid, 7)

    def test_soft_matches_require_review_and_do_not_cross_projects(self):
        self.enable(auto_file="on")
        first = self.upload(text="Project ID GP-33\nEquipment ID: AX-491")
        archive.run_next()
        self.ai.return_value = {"pages": [{"page": 1, "kind": "manual"}]}
        second = self.upload("second.txt", "Equipment ID: AX-491")
        archive.run_next()
        ArchiveRecord.objects.update(source_path="")
        response = self.client.get(self.url, {"state": "review"})
        rows = list(response.context["page"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["result"]["suggestion"]["name"], "GP-33")
        self.assertFalse(second.archive_record.projects.exists())
        record = ArchiveRecord.objects.get(document=second)
        suggestion = rows[0]["result"]["suggestion"]
        self.assertIn("AX-491", suggestion["quote"])
        self.client.post(self.url, {"action": "link", "name": "Second project", "document": first.pk})
        self.assertEqual(self.client.get(self.url, {"state": "review"}).context["page"].paginator.count, 0)
        response = self.client.post(self.url, {"action": "accept", "document": second.pk,
            str(second.pk): record.updated_at.isoformat(), "target_" + str(second.pk): suggestion["target"]})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(record.projects.exists())

    def test_photo_and_workbook_routing(self):
        from io import BytesIO
        from PIL import Image
        from openpyxl import Workbook
        self.enable()
        stream = BytesIO()
        Image.new("RGB", (100, 50), "white").save(stream, "PNG")
        image = self.upload("label.png", "Label", stream.getvalue())
        self.ai.return_value = {"pages": [{"page": 1, "kind": "photo", "caption": "Printed equipment label"}]}
        with patch("kb.archive_reader.llm_settings", return_value={"vision": True}):
            archive.run_next()
        self.assertTrue(self.ai.call_args.kwargs["images"])
        self.assertEqual(image.archive_record.result["sections"][0]["fields"]["画面描述"], "Printed equipment label")
        book = Workbook()
        book.active.append(["ID", "Value"])
        book.active.append(["A", "50"])
        stream = BytesIO()
        book.save(stream)
        table = self.upload("list.xlsx", "ID | Value", stream.getvalue())
        archive.run_next()
        self.assertEqual(table.archive_record.kind, "spreadsheet")
        self.assertIn("Value", table.archive_record.result["sections"][0]["fields"]["列名"])

    def test_concurrent_requeue_does_not_publish_stale_result(self):
        self.enable(auto_file="on")
        doc = self.upload()
        def changed(*_):
            archive.queue(Document.objects.filter(pk=doc.pk))
            return {"kind": "manual", "warnings": [], "suggestion": {"exact": True, "code": "OLD"}}, []
        with patch("kb.archive_reader.analyze", side_effect=changed):
            archive.run_next()
        item = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(item.status, "pending")
        self.assertFalse(item.projects.exists())
        archive.run_next()
        self.assertEqual(item.projects.get().name, "GP-33")

    def test_agent_and_readonly_archive_permissions(self):
        from kb.agent import _build_agent
        self.enable()
        doc = self.upload()
        archive.run_next()
        def names(user, **kwargs):
            with patch("langchain.agents.create_agent", side_effect=lambda **params: params["tools"]), \
                    patch("kb.agent._get_llm", return_value=object()):
                tools = _build_agent("", "archive-agent", {}, 5, None, relationship_user_id=user.pk, **kwargs)
            return {t.__name__ for t in tools}
        self.assertIn("archive_lookup", names(self.owner))
        self.assertIn("drawing_bom", names(self.owner))
        self.assertNotIn("archive_lookup", names(self.owner, allowed_kb_slugs=[]))
        self.assertNotIn("archive_lookup", names(self.other))
        self.kb.visibility = "shared"
        self.kb.save()
        self.client.force_login(self.other)
        self.assertContains(self.client.get(self.url), doc.original_name)
        self.assertNotContains(self.client.get(self.url), 'id="arc-batch"')
        self.assertEqual(self.client.post(self.url, {"action": "settings"}).status_code, 404)
        self.assertTrue(ArchivePolicy.objects.get(kb=self.kb).enabled)
        doc.kb.visibility = "individual"
        doc.kb.save()
        self.assertNotContains(self.client.get(self.url), doc.original_name)

    def test_field_focus_in_manual_inspection_and_certificate_sections(self):
        self.enable()
        raw = build_pdf([{'text': [(35, 55, 'Repeated', 14)]},
                         {'text': [(35, 55, 'Repeated', 14), (42, 100, 'LOT-7242', 12)]}])
        self.ai.return_value = {'pages': [{'page': p, 'kind': 'manual'} for p in (1, 2)]}
        doc = self.upload('manual.pdf', raw=raw)
        with patch('kb.archive_reader._read_fields', return_value={}):
            archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        record.result = {'sections': [
            {'kind': 'manual', 'page': 1, 'end': 2, 'fields': {'手册名称': 'Repeated'}},
            {'kind': 'inspection', 'page': 1, 'end': 2, 'fields': {'报告编号': 'Unknown-A'}},
            {'kind': 'certificate', 'page': 1, 'end': 2, 'fields': {'炉批号': 'LOT-7242'}}]}
        record.save()
        selection = RagSelection(lambda k: True, [], [])
        lookup = lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selection)
        url = reverse('kb:source_focus', args=[doc.pk])
        with patch('kb.ocr_client.page_regions', side_effect=AssertionError('No additional OCR')):
            lookup('ref')
            self.assertTrue(visible_citations(selection.citations, self.owner))
            refs = {c['source_focus']['label']: c['source_focus'] for c in selection.citations}
            self.assertEqual(len(refs), 3)

            def fetch(name):
                return self.client.get(url, {'target': refs[name]['id'], 'v': refs[name]['version']})

            for key in ('手册名称', '报告编号'):
                result = fetch(key).json()
                self.assertEqual(result['source_pages'], [0, 1])
                self.assertEqual(result['blocks'], [])
                self.assertEqual(result['location_precision'], 'page')
            hit = fetch('炉批号').json()
            self.assertEqual(hit['quote'], 'LOT-7242')
            self.assertEqual(hit['initial_page'], 1)
            self.assertEqual(hit['blocks'][0]['page'], 1)
            self.assertEqual(hit['location_precision'], 'region')
            self.client.force_login(self.other)
            self.assertEqual(fetch('炉批号').status_code, 404)
            self.client.force_login(self.owner)
            record.result['sections'][2]['fields']['炉批号'] = 'Updated'
            record.save()
            self.assertEqual(fetch('炉批号').status_code, 404)


class RegisterTests(ArchiveCase):
    """The register files by comparison; a printed ID, a manager's edit and a hand-made choice outrank it."""

    def compared(self, *replies):
        """The classifier keeps its reply; each comparison takes the next reply, or the exception, in turn."""
        classify = {"pages": [{"page": 1, "kind": "manual"}], "code": "GP-33", "reason": "Printed on cover"}
        queue = list(replies)
        self.calls = []

        def answer(system, data, **options):
            self.calls.append((system, data))
            if system is archive_reader.CLASSIFY:
                return classify
            reply = queue.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply
        self.ai.side_effect = answer
        return queue

    def reply(self, name, match=None, candidate=None, facts=None, row=None):
        facts = {"name": name, "suppliers": [], **(facts or {})}
        return {"facts": facts, "row": row or facts, "match": match, "candidate": candidate,
                "page": 1, "quote": "Project No. GP-33", "reason": "Printed on the cover"}

    def project(self, record):
        return record.projects.get()

    def test_off_by_default_then_a_new_row_for_each_project(self):
        self.enable()
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        self.assertNotIn("registry", first.archive_record.result)
        self.assertEqual(self.ai.call_count, 1)
        ArchivePolicy.objects.update(registry=True)
        queue = self.compared(self.reply("Phase one", facts={"location": "BOH", "period": "2012"}),
                              self.reply("Phase two"))
        second = self.upload("two.txt", "Project No. GP-33\nPhase one again")
        archive.run_next()
        third = self.upload("three.txt", "Project No. GP-77\nPhase two")
        archive.run_next()
        self.assertEqual(queue, [])
        row = self.project(second.archive_record)
        self.assertEqual((row.name, row.code, row.location, row.period), ("Phase one", "GP-33", "BOH", "2012"))
        other = self.project(third.archive_record)
        self.assertEqual((other.name, other.code), ("Phase two", "GP-77"))
        self.assertEqual(ArchiveProject.objects.count(), 2)

    def test_a_match_completes_the_row_and_keeps_what_it_had(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", facts={"suppliers": ["Acme"]}))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.compared(self.reply("First phase", match=row.pk, facts={"suppliers": ["Bid"]},
                                 row={"name": "Phase one", "suppliers": ["Bid", "Crow"], "period": "2012–2013"}),
                      self.reply("Phase two"))
        second = self.upload("two.txt", "Project No. GP-33\nPhase one again")
        archive.run_next()
        # The comparison sees which files a row already holds, so a document of the same series can find it.
        self.assertEqual(self.calls[-1][1]["register"][0]["examples"], ["one.txt"])
        self.assertEqual(self.project(second.archive_record).pk, row.pk)
        row.refresh_from_db()
        self.assertEqual((row.name, row.period, row.suppliers, row.aliases),
                         ("Phase one", "2012–2013", ["Acme", "Bid", "Crow"], ["First phase"]))
        third = self.upload("three.txt", "Project No. GP-55\nPhase two")
        archive.run_next()
        other = self.project(third.archive_record)
        self.assertEqual((other.pk, other.name, other.code), (ArchiveProject.objects.exclude(pk=row.pk).get().pk, "Phase two", "GP-55"))
        page = self.client.get(self.url, {"project": row.pk})
        self.assertContains(page, "项目信息表")
        self.assertContains(page, "Acme、Bid、Crow")

    def test_a_candidate_waits_and_a_printed_id_outweighs_the_comparison(self):
        self.enable(registry="on", auto_file="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.compared(self.reply("Phase one?", candidate=row.pk), self.reply("Phase one", match=row.pk))
        unsure = self.upload("unsure.txt", "Equipment ID: AX-9\nPhase one maybe")
        archive.run_next()
        self.assertFalse(unsure.archive_record.projects.exists())
        response = self.client.get(self.url, {"state": "review"})
        hint = response.context["page"][0]["result"]["suggestion"]
        self.assertEqual((hint["target"], hint["name"]), (row.pk, "Phase one"))
        data = {"action": "accept", "document": unsure.pk, str(unsure.pk): unsure.archive_record.updated_at.isoformat(),
                "target_" + str(unsure.pk): str(row.pk)}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(self.project(unsure.archive_record), row)
        other = self.upload("other.txt", "Project No. GP-55\nPhase one drawings")
        archive.run_next()
        record = other.archive_record
        self.assertFalse(record.projects.exists())
        self.assertIn(archive.CONFLICT, record.result["warnings"])
        self.assertEqual(record.result["registry"]["candidate"], row.pk)
        self.assertEqual(self.client.get(self.url, {"state": "errors"}).context["page"].paginator.count, 1)

    def test_manager_edits_hold_until_unlocked(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        response = self.client.post(self.url, {"action": "project", "project": row.pk, "name": "Renamed",
                                               "location": "Site A", "suppliers": "Acme\n\nacme\nBid"})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.name, row.location, row.suppliers, row.locked),
                         ("Renamed", "Site A", ["Acme", "Bid"], ["location", "name", "suppliers"]))
        self.compared(self.reply("Renamed", match=row.pk, row={"name": "Renamed", "location": "Site B", "period": "2012",
                                                                "suppliers": ["Crow"], "summary": "Offices"}))
        second = self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual(self.project(second.archive_record).pk, row.pk)
        self.assertEqual((row.name, row.location, row.suppliers, row.period, row.summary),
                         ("Renamed", "Site A", ["Acme", "Bid"], "2012", "Offices"))
        self.assertEqual(self.client.post(self.url, {"action": "unlock", "project": row.pk}).status_code, 302)
        self.compared(self.reply("Renamed", match=row.pk, row={"name": "Renamed", "location": "Site C"}))
        third = self.upload("three.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual((row.location, row.locked), ("Site C", []))
        self.assertEqual(self.client.post(self.url, {"action": "project", "project": row.pk, "name": ""}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "unlock", "project": "x"}).status_code, 400)
        page = self.client.get(self.url)
        self.assertContains(page, "项目信息表")
        self.assertContains(page, "Renamed")

    def test_a_hand_made_choice_keeps_its_project_and_gains_facts(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.client.post(self.url, {"action": "move", "document": first.pk, "name": "Chosen"})
        chosen = self.project(first.archive_record)
        self.compared(self.reply("Phase one", match=row.pk, facts={"location": "BOH"},
                                 row={"name": "Phase one", "location": "ELSEWHERE"}))
        self.client.post(self.url, {"action": "history", "scope": "all"})
        archive.run_next()
        record = ArchiveRecord.objects.get(document=first)
        self.assertEqual((self.project(record), record.result["registry"]["facts"]["location"]), (chosen, "BOH"))
        chosen.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual((chosen.location, row.location), ("BOH", ""))

    def test_register_only_scope_compares_without_reading_again_and_seeds_from_the_tracker(self):
        self.enable(registry="on")
        self.compared({"reason": "No project stated"}, {"reason": "No project stated"})
        first = self.upload("one.txt", "Phase one\nBOH")
        second = self.upload("two.txt", "Phase two\nTD 3F")
        archive.run_next()
        archive.run_next()
        self.assertFalse(ArchiveProject.objects.exists())
        item = TrackerItem.objects.create(tracker=KbTracker.objects.create(kb=self.kb), name="PAB 精装")
        Document.objects.filter(pk=first.pk).update(tracker_item=item)
        self.ai.reset_mock()
        queue = self.compared(self.reply("PAB 精装", facts={"suppliers": ["Acme"]}),
                              self.reply("Phase two", facts={"location": "TD 3F"}))
        response = self.client.post(self.url, {"action": "history", "scope": "projects", "seed": "on"})
        self.assertEqual(response.status_code, 302)
        seeded = ArchiveProject.objects.get(name="PAB 精装")
        seeded_record = ArchiveRecord.objects.get(document=first)
        self.assertEqual((seeded_record.projects.get(), seeded_record.project_locked, seeded_record.status), (seeded, True, "matching"))
        self.assertEqual(ArchiveRecord.objects.filter(status="matching").count(), 2)
        with patch("kb.archive_reader.analyze", side_effect=AssertionError("nothing is read again")):
            self.assertTrue(archive.run_next())
            self.assertTrue(archive.run_next())
            self.assertFalse(archive.run_next())
        self.assertEqual(queue, [])
        self.assertEqual(ArchiveRecord.objects.filter(status="ready").count(), 2)
        seeded.refresh_from_db()
        self.assertEqual(seeded.suppliers, ["Acme"])
        opened = self.project(second.archive_record)
        self.assertEqual((opened.name, opened.location), ("Phase two", "TD 3F"))
        self.assertEqual((second.archive_record.kind, self.ai.call_count), ("manual", 2))

    def test_the_comparison_never_renames_a_project_or_rewrites_its_scope(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one; a long explanation of this document that is not a name"))
        first = self.upload()
        archive.run_next()
        row = self.project(first.archive_record)
        self.assertEqual((row.name, row.summary), ("Phase one", ""))
        self.compared(self.reply("Better name", match=row.pk,
                                 row={"name": "Better name", "summary": "Scope from document two", "location": "Site B"}))
        second = self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual((row.name, row.summary, row.location, row.aliases), ("Phase one", "Scope from document two", "Site B", ["Better name"]))
        self.compared(self.reply("Best name", match=row.pk, row={"name": "Best name", "summary": "Scope from document three"}))
        third = self.upload("three.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual((row.name, row.summary), ("Phase one", "Scope from document two"))

    def test_contractors_and_material_suppliers_are_kept_apart(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", facts={"contractors": ["Builder A"], "suppliers": ["Acme"]}))
        doc = self.upload()
        archive.run_next()
        row = self.project(doc.archive_record)
        self.assertEqual((row.contractors, row.suppliers), (["Builder A"], ["Acme"]))
        selected = RagSelection(lambda k: True, [], [])
        result = json.loads(lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selected)("ref"))
        self.assertEqual(result["records"][0]["project_info"]["contractors"], ["Builder A"])
        response = self.client.post(self.url, {"action": "project", "project": row.pk, "name": row.name,
                                               "contractors": "Builder A\nBuilder B", "suppliers": "Acme"})
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.contractors, row.suppliers, row.locked),
                         (["Builder A", "Builder B"], ["Acme"], ["contractors", "name", "suppliers"]))

    def test_recover_sends_each_interrupted_record_back_to_its_own_queue(self):
        self.enable(registry="on")
        first = self.upload("one.txt")
        second = self.upload("two.txt")
        ArchiveRecord.objects.filter(document=first).update(status="checking")
        ArchiveRecord.objects.filter(document=second).update(status="running")
        archive.recover()
        self.assertEqual(ArchiveRecord.objects.get(document=first).status, "matching")
        self.assertEqual(ArchiveRecord.objects.get(document=second).status, "pending")

    def test_turning_the_register_off_releases_queued_comparisons(self):
        self.enable(registry="on")
        doc = self.upload()
        archive.run_next()
        self.assertEqual(self.client.post(self.url, {"action": "history", "scope": "projects"}).status_code, 302)
        self.assertEqual(ArchiveRecord.objects.get(document=doc).status, "matching")
        self.enable()
        self.ai.reset_mock()
        self.assertTrue(archive.run_next())
        self.assertFalse(archive.run_next())
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual((record.status, self.ai.call_count), ("ready", 0))
        self.assertEqual(self.client.post(self.url, {"action": "history", "scope": "projects"}).status_code, 400)

    def test_a_failed_comparison_changes_nothing_and_a_changed_setting_discards_the_result(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.compared(ValueError("service down"))
        self.client.post(self.url, {"action": "history", "scope": "projects"})
        self.assertTrue(archive.run_next())
        record = ArchiveRecord.objects.get(document=first)
        self.assertEqual((record.status, self.project(record)), ("ready", row))
        self.assertIn(archive.UNMATCHED, record.result["warnings"])
        self.assertEqual(self.client.get(self.url, {"state": "errors"}).context["page"].paginator.count, 1)

        def switched(*_):
            ArchivePolicy.objects.update(registry=False)
            return {"kind": "manual", "warnings": [], "suggestion": {}}, []
        archive.queue(Document.objects.filter(pk=first.pk))
        with patch("kb.archive_reader.analyze", side_effect=switched):
            self.assertTrue(archive.run_next())
        self.assertEqual(ArchiveRecord.objects.get(document=first).status, "waiting")

    def test_lookup_reads_the_project_details(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", facts={"location": "BOH", "period": "2012", "suppliers": ["Acme"]}))
        doc = self.upload()
        archive.run_next()
        selected = RagSelection(lambda k: True, [], [])
        result = json.loads(lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selected)("ref"))
        self.assertEqual(result["records"][0]["project_info"], {"code": "GP-33", "location": "BOH", "period": "2012", "suppliers": ["Acme"]})
        self.assertTrue(validate_sources(selected.evidence, self.owner.pk))

    def test_only_a_manager_edits_the_register(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one"))
        doc = self.upload()
        archive.run_next()
        row = self.project(doc.archive_record)
        self.kb.visibility = "shared"
        self.kb.save()
        self.client.force_login(self.other)
        page = self.client.get(self.url)
        self.assertContains(page, "项目信息表")
        self.assertNotContains(page, 'value="project"')
        self.assertEqual(self.client.post(self.url, {"action": "project", "project": row.pk, "name": "X"}).status_code, 404)
