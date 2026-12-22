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
from kb.models import ArchivePolicy, ArchiveRecord, Document, KnowledgeBase
from kb.publication import validate_sources, visible_citations
from kb.rag_selection import RagSelection
from kb.tests.pdf_samples import build_pdf


class ArchiveTests(TestCase):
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
