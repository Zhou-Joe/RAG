"""Mixed reference archives keep the original file, tracker and evidence boundaries intact."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, TransactionTestCase, override_settings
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

    def test_the_centre_opens_a_library_on_its_smart_archive_once_it_is_on(self):
        centre = reverse("kb:manage_list")
        documents = reverse("kb:manage_detail", args=["ref"])
        self.assertContains(self.client.get(centre), f'class="kb-name-link" href="{documents}"')
        self.enable()
        page = self.client.get(centre)
        self.assertContains(page, f'class="kb-name-link" href="{self.url}"')
        self.assertContains(page, f'href="{self.url}">知识库主页</a>')
        self.assertNotContains(page, f'class="kb-name-link" href="{documents}"')
        panel = self.client.get(centre, {"_fragment": "catalog"})
        self.assertContains(panel, f'class="kb-name-link" href="{self.url}"')
        self.assertContains(panel, f'href="{self.url}">知识库主页</a>')
        ArchivePolicy.objects.filter(kb=self.kb).update(enabled=False)
        self.assertContains(self.client.get(centre), f'class="kb-name-link" href="{documents}"')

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

    def test_a_drawing_page_without_a_title_block_is_skipped_without_an_error(self):
        self.enable()
        self.ai.return_value = {"pages": [{"page": p, "kind": "manual" if p == 1 else "drawing"} for p in (1, 2, 3)]}
        raw = build_pdf([{"text": [(10, 20, f"Page {p}", 15)]} for p in (1, 2, 3)])
        doc = self.upload("mixed.pdf", raw=raw)
        readings = [drawing_reader.normalise({"kind": "assembly", "title": {"drawing": "X-14", "sheet": "1/2"}}),
                    drawing_reader.normalise({"kind": "not_drawing"})]
        with patch("kb.drawing_reader.recognise", side_effect=readings), \
                self.assertNoLogs("kb.archive_reader", level="WARNING"):
            archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(list(record.sheets.values_list("page", flat=True)), [2])
        self.assertIn("图纸页 3 未识别到图签，未读取图纸信息，请核对原件和类型。", record.result["warnings"])

    def test_appendix_drawings_keep_ocr_and_corrected_values(self):
        self.enable()
        self.ai.return_value = {"pages": [{"page": p, "kind": "drawing" if p > 1 else "manual"}
                                          for p in (1, 2, 3)]}
        raw = build_pdf([{"text": [(10, 20, f"Page {p}", 15)]} for p in (1, 2, 3)])
        doc = self.upload("mixed.pdf", raw=raw)
        readings = [drawing_reader.normalise({"kind": "assembly", "title": {
            "drawing": "X-14", "revision": "B", "sheet": f"{p}/2"}, "bom": [{"item": "2", "qty": "3"}],
            "views": [{"view": "FRONT", "box": [120, 250, 555, 570]}]})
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
        views = direct_tools(KnowledgeBase.objects.all(), lambda k: [doc.kb.slug], lambda k: True, selection, "ref")[-1]
        self.assertTrue(json.loads(views(sheet_id=sheet.pk))['views'][0]['image_available'])
        image, = next(ref['images'] for ref in selection.citations if ref['images'])
        self.assertEqual(self.client.get(image).status_code, 200)
        response = self.client.post(reverse("kb:drawing_review", args=["ref", sheet.pk]), {
            "action": "correct", "path": "title.drawing", "drawing": "X-15", "version": sheet.updated_at.isoformat()})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(validate_sources(selection.evidence, self.owner.pk))
        self.assertEqual(self.client.get(image).status_code, 404)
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


class RegisterCase(ArchiveCase):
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
            if system == archive_reader.archive_matching.VERIFY:
                return {"action": "wait"}
            reply = queue.pop(0)
            if isinstance(reply, BaseException):
                raise reply
            return reply
        self.ai.side_effect = answer
        return queue

    def reply(self, name, match=None, candidate=None, fields=None, row=None, correct=None, remember=None, forget=None):
        """One comparison: what the document says in `fields`, what the row should gain in `row`, what it should
        have corrected in `correct`, and what the model learned about recognising projects."""
        policy = ArchivePolicy.objects.filter(kb=self.kb).first()
        return {"kind": "manual", "facts": {"name": name, "fields": fields or {}}, "match": match, "candidate": candidate,
                "page": 1, "quote": "Project No. GP-33", "reason": "Printed on the cover",
                "row": {"fields": row or {}, "correct": correct or {}}, "remember": remember or [], "forget": forget or [],
                "notes_digest": archive.notes_digest(policy.notes if policy else [])}

    def project(self, record):
        return record.projects.get()


class RegisterTests(RegisterCase):
    def test_off_by_default_then_a_new_row_for_each_project(self):
        self.enable()
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        self.assertNotIn("registry", first.archive_record.result)
        self.assertEqual(self.ai.call_count, 1)
        ArchivePolicy.objects.update(registry=True)
        queue = self.compared(self.reply("Phase one", fields={"施工地点": "BOH", "工期": "2012"}),
                              self.reply("Phase two"))
        second = self.upload("two.txt", "Project No. GP-33\nPhase one again")
        archive.run_next()
        third = self.upload("three.txt", "Project No. GP-77\nPhase two")
        archive.run_next()
        self.assertEqual(queue, [])
        row = self.project(second.archive_record)
        self.assertEqual((row.name, row.code, row.fields), ("Phase one", "GP-33", {"施工地点": "BOH", "工期": "2012"}))
        other = self.project(third.archive_record)
        self.assertEqual((other.name, other.code), ("Phase two", "GP-77"))
        self.assertEqual(ArchiveProject.objects.count(), 2)

    def test_a_match_completes_the_row_adds_to_lists_and_applies_corrections(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", fields={"施工方": ["Acme"]}))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.compared(self.reply("First phase", match=row.pk, fields={"施工方": ["Bid"]},
                                 row={"工期": "2012–2013", "合同": "C-1"}, correct={"工期": "2012–2014"}),
                      self.reply("Phase two"))
        second = self.upload("two.txt", "Project No. GP-33\nPhase one again")
        archive.run_next()
        # The comparison sees which files a row already holds and what the row says, so a document of the same
        # series finds it and keeps to its field names.
        register = self.calls[-1][1]["register"]
        self.assertEqual((register[0]["examples"], register[0]["fields"]), (["one.txt"], {"施工方": ["Acme"]}))
        self.assertEqual(self.project(second.archive_record).pk, row.pk)
        row.refresh_from_db()
        self.assertEqual((row.name, row.fields, row.aliases),
                         ("Phase one", {"施工方": ["Acme", "Bid"], "工期": "2012–2014", "合同": "C-1"}, ["First phase"]))
        third = self.upload("three.txt", "Project No. GP-55\nPhase two")
        archive.run_next()
        other = self.project(third.archive_record)
        self.assertEqual((other.pk, other.name, other.code),
                         (ArchiveProject.objects.exclude(pk=row.pk).get().pk, "Phase two", "GP-55"))
        page = self.client.get(self.url, {"project": row.pk})
        self.assertContains(page, "项目信息表")
        self.assertContains(page, "Acme；Bid")

    def test_another_spelling_of_a_place_does_not_grow_the_row(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", fields={
            "施工地点": "610 - PROJECT ADMINISTRATION BUILDING 项目行政楼，BACK OF HOUSE 后勤区",
            "总包": ["中国建筑第八工程局有限公司", "China Construction Eighth Engineering Division Co., Limited"]}))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.assertEqual(row.fields["总包"], ["中国建筑第八工程局有限公司",
                                            "China Construction Eighth Engineering Division Co., Limited"])
        # Every file spells the place its own way; the row keeps the place, once, in its shortest spelling.
        for number, spelling in enumerate(("PAB（项目行政楼 / 610 - PROJECT ADMINISTRATION BUILDING）", "项目行政楼", "后勤区"), 2):
            self.compared(self.reply("First phase", match=row.pk, fields={"施工地点": [spelling]}))
            self.upload(f"doc{number}.txt", "Project No. GP-33\nPhase one again")
            archive.run_next()
        row.refresh_from_db()
        self.assertEqual(row.fields["施工地点"], ["项目行政楼", "后勤区"])

    def test_a_library_can_read_every_page_in_detail_once_a_document_is_filed(self):
        self.enable(registry="on")
        self.assertFalse(ArchivePolicy.objects.get(kb=self.kb).auto_deep, 'on by default')
        self.assertContains(self.client.get(self.url), 'name="auto_deep"')
        self.compared(self.reply("Phase one"))
        doc = self.upload("one.txt", "Project No. GP-33\nOperations")
        archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual((record.status, record.result["quick"]), ("ready", True), 'read in detail by default')
        self.enable(registry="on", auto_deep="on")
        self.compared(self.reply("First phase"), self.reply("First phase"))
        doc = self.upload("two.txt", "Project No. GP-33\nOperations again")
        archive.run_next()
        record = ArchiveRecord.objects.get(document=doc)
        self.assertEqual(record.status, "deep_pending")
        self.assertEqual(record.projects.count(), 1, 'not filed before the detailed reading')
        archive.run_next()
        self.assertFalse(archive.run_next())
        record.refresh_from_db()
        self.assertEqual((record.status, record.result.get("quick"), record.result["deep"]),
                         ("ready", None, archive.digest(doc.md_content)))
        self.assertTrue(record.result["sections"], 'no detailed reading')
        self.assertEqual(record.projects.count(), 1, 'the detailed reading moved the document')
        # Filing the same content again keeps what was read and does not read it twice.
        sections = record.result["sections"]
        archive.queue_register(Document.objects.filter(pk=doc.pk))
        archive.run_next()
        record.refresh_from_db()
        self.assertEqual((record.status, record.result["sections"]), ("ready", sections))

    def test_a_candidate_is_filed_by_type_and_can_still_be_moved(self):
        self.enable(registry="on", auto_file="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.compared(self.reply("Phase one?", candidate=row.pk), self.reply("Phase one", match=row.pk))
        unsure = self.upload("unsure.txt", "Equipment ID: AX-9\nPhase one maybe")
        archive.run_next()
        self.assertFalse(unsure.archive_record.projects.exists())
        response = self.client.get(self.url, {"state": "by_kind"})
        self.assertEqual(response.context["page"][0]["doc"], unsure)
        self.assertEqual(response.context["unfiled"], 0)
        self.assertNotContains(response, "等待新线索")
        self.assertNotContains(response, "待确认建议")
        data = {"action": "move", "document": unsure.pk, "project": row.pk}
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.assertEqual(self.project(unsure.archive_record), row)
        other = self.upload("other.txt", "Project No. GP-55\nPhase one drawings")
        archive.run_next()
        record = other.archive_record
        self.assertFalse(record.projects.exists())
        self.assertEqual(record.result["registry"]["filed_by_kind"], record.kind)
        self.assertNotIn("pending_evidence", record.result["registry"])
        self.assertEqual(record.result["registry"]["candidate"], row.pk)
        self.assertEqual(self.client.get(self.url, {"state": "errors"}).context["page"].paginator.count, 0)

    def test_manager_edits_hold_until_unlocked(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one", fields={"地点": "Site Z"}))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        typed = {"action": "project", "project": row.pk, "name": "Renamed", "fields": "地点 = Site A\n施工方 = Acme ； acme；Bid",
                 "locks_present": "1", "locked": ["name", "地点", "施工方"]}
        # A line without a name is refused as a whole: nothing is saved half way.
        self.assertEqual(self.client.post(self.url, {**typed, "fields": typed["fields"] + "\n没有等号的一行"}).status_code, 400)
        self.assertEqual(self.client.post(self.url, typed).status_code, 302)
        row.refresh_from_db()
        self.assertEqual((row.name, row.fields, row.locked),
                         ("Renamed", {"地点": "Site A", "施工方": ["Acme", "Bid"]}, ["name", "地点", "施工方"]))
        self.compared(self.reply("Renamed", match=row.pk, row={"地点": "Site B", "工期": "2012", "阶段": "Offices"},
                                 correct={"地点": "Elsewhere"}))
        second = self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual(self.project(second.archive_record).pk, row.pk)
        self.assertEqual(row.fields, {"地点": "Site A", "施工方": ["Acme", "Bid"], "工期": "2012", "阶段": "Offices"})
        self.assertEqual(self.client.post(self.url, {"action": "unlock", "project": row.pk}).status_code, 302)
        self.compared(self.reply("Renamed", match=row.pk, correct={"地点": "Site C"}))
        third = self.upload("three.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual((row.fields["地点"], row.locked), ("Site C", []))
        self.assertEqual(self.client.post(self.url, {"action": "project", "project": row.pk, "name": ""}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"action": "unlock", "project": "x"}).status_code, 400)
        page = self.client.get(self.url)
        self.assertContains(page, "项目信息表")
        self.assertContains(page, "Renamed")
        self.assertContains(page, "Site C")
        self.assertContains(page, "识别要点")

    def test_a_hand_made_choice_keeps_its_project_and_gains_facts(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one"))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        row = self.project(first.archive_record)
        self.client.post(self.url, {"action": "move", "document": first.pk, "name": "Chosen"})
        chosen = self.project(first.archive_record)
        self.compared(self.reply("Phase one", match=row.pk, fields={"地点": "BOH"}, row={"其它": "x"}, correct={"地点": "ELSEWHERE"}))
        self.client.post(self.url, {"action": "history", "scope": "all"})
        archive.run_next()
        record = ArchiveRecord.objects.get(document=first)
        self.assertEqual((self.project(record), record.result["registry"]["facts"]["fields"]["地点"]), (chosen, "BOH"))
        chosen.refresh_from_db()
        row.refresh_from_db()
        self.assertEqual((chosen.fields, row.fields), ({"地点": "BOH"}, {}))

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
        queue = self.compared(self.reply("PAB 精装", fields={"施工方": ["Acme"]}),
                              self.reply("Phase two", fields={"地点": "TD 3F"}))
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
        self.assertEqual(seeded.fields, {"施工方": ["Acme"]})
        opened = self.project(second.archive_record)
        self.assertEqual((opened.name, opened.fields), ("Phase two", {"地点": "TD 3F"}))
        self.assertEqual((second.archive_record.kind, self.ai.call_count), ("manual", 2))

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
        self.compared(self.reply("Phase one", fields={"地点": "BOH", "工期": "2012", "施工方": ["Acme"]}))
        doc = self.upload()
        archive.run_next()
        selected = RagSelection(lambda k: True, [], [])
        result = json.loads(lookup_tool(KnowledgeBase.objects.all(), lambda k: True, selected)("ref"))
        self.assertEqual(result["records"][0]["project_info"], {"code": "GP-33", "地点": "BOH", "工期": "2012", "施工方": "Acme"})
        self.assertTrue(validate_sources(selected.evidence, self.owner.pk))

    def test_the_comparison_never_renames_a_project_and_keeps_the_text_it_has(self):
        self.enable(registry="on")
        self.compared(self.reply("Phase one; a long explanation of this document that is not a name", fields={"阶段": "First scope"}))
        first = self.upload()
        archive.run_next()
        row = self.project(first.archive_record)
        self.assertEqual((row.name, row.fields), ("Phase one", {"阶段": "First scope"}))
        self.compared(self.reply("Better name", match=row.pk, row={"地点": "Site B"}, correct={"阶段": "Wider scope"}))
        second = self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        self.assertEqual((row.name, row.fields, row.aliases),
                         ("Phase one", {"阶段": "Wider scope", "地点": "Site B"}, ["Better name"]))
        self.compared(self.reply("Best name", match=row.pk, row={"阶段": "Another scope"}))
        third = self.upload("three.txt", "Project No. GP-33\nMore")
        archive.run_next()
        row.refresh_from_db()
        # A text that is already there stays: replacing it is a correction and has to say so.
        self.assertEqual((row.name, row.fields["阶段"]), ("Phase one", "Wider scope"))

    def test_what_a_comparison_learns_is_kept_for_the_next_ones(self):
        self.enable(registry="on")
        cue = "首页写着 Project No. GP-33 的文件属于项目「Phase one」。"
        self.compared(self.reply("Phase one", remember=[cue]))
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, [cue])
        row = self.project(first.archive_record)
        self.compared(self.reply("Phase one", match=row.pk, remember=[cue.upper(), "GP-55 开头的文件是另一个项目。"], forget=[0, 7]),
                      self.reply("Phase one?", candidate=row.pk, remember=["拿不准时学到的东西不算数。"]))
        second = self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        self.assertEqual(self.calls[-1][1]["notes"], [cue])
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, ["GP-55 开头的文件是另一个项目。"])
        self.upload("unsure.txt", "No code here")
        archive.run_next()
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, ["GP-55 开头的文件是另一个项目。"])
        # A manager may replace what was gathered by typing the notes.
        self.client.post(self.url, {"action": "settings", "enabled": "on", "suggest": "on", "pre_read": "on",
                                    "auto_file": "on", "registry": "on", "notes": "我写的一条\n\n第二条；也删了"})
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, ["我写的一条", "第二条；也删了"])
        # Switching the register off and on again keeps them.
        for extra in ({}, {"registry": "on"}):
            self.client.post(self.url, {"action": "settings", "enabled": "on", "suggest": "on", "pre_read": "on", **extra})
            self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, ["我写的一条", "第二条；也删了"])

    def test_the_page_shows_the_fields_in_use_the_facts_and_the_notes(self):
        self.enable(registry="on")
        cue = "首页写着 Project No. GP-33 的文件属于项目「Phase one」。"
        self.compared(self.reply("Phase one", fields={"施工地点": "BOH", "工期": "2012"}, remember=[cue]))
        doc = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        html = self.client.get(self.url).content.decode()
        self.assertIn('<th>项目</th><th>编号</th><th translate="no">施工地点</th><th translate="no">工期</th><th>文件数</th>', html)
        self.assertIn('<td translate="no">BOH</td><td translate="no">2012</td>', html)
        payload = html.split('<script id="arc-editor-data" type="application/json">', 1)[1].split("</script>", 1)[0]
        data = json.loads(payload)[str(self.project(doc.archive_record).pk)]
        self.assertEqual(data["fields"], "施工地点 = BOH\n工期 = 2012")
        self.assertIn(cue, html)
        self.assertIn('<small translate="no">施工地点：BOH</small>', html)
        page = self.client.get(self.url, {"project": self.project(doc.archive_record).pk}).content.decode()
        self.assertIn('<dt translate="no">施工地点</dt><dd translate="no">BOH</dd>', page)
        # Without the register the notes are not offered.
        self.client.post(self.url, {"action": "settings", "enabled": "on", "suggest": "on", "pre_read": "on"})
        self.assertNotIn(cue, self.client.get(self.url).content.decode())

    def test_a_note_that_points_at_a_register_row_by_number_is_not_kept(self):
        # What is kept guides later documents: a row number tells a later comparison nothing once rows move.
        self.enable(registry="on")
        rule = "首页 Submittal Package 的 Project 栏最可靠，优先据此判断归属。"
        self.compared(self.reply("Phase one", remember=["供应商 Acme → 行1", rule, "Acme 的报审都归 row 1"]))
        doc = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, [rule])

    def test_notes_a_manager_moved_meanwhile_are_not_dropped_by_a_late_reply(self):
        self.enable(registry="on")
        ArchivePolicy.objects.filter(kb=self.kb).update(notes=["旧要点一", "旧要点二"])
        cue = "首页写着 Project No. GP-33 的文件属于项目「Phase one」。"
        self.compared(self.reply("Phase one", remember=[cue], forget=[1]))
        answer, self.ai.side_effect = self.ai.side_effect, None
        # The manager rewrites the notes while the comparison is still running.
        self.ai.side_effect = lambda *a, **k: (ArchivePolicy.objects.filter(kb=self.kb).update(notes=["经理改写的要点"]),
                                               answer(*a, **k))[1]
        first = self.upload("one.txt", "Project No. GP-33\nPhase one")
        archive.run_next()
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, ["经理改写的要点", cue])
        # Unchanged notes can still be corrected.
        row = self.project(first.archive_record)
        self.compared(self.reply("Phase one", match=row.pk, forget=[0]))
        self.upload("two.txt", "Project No. GP-33\nMore")
        archive.run_next()
        self.assertEqual(ArchivePolicy.objects.get(kb=self.kb).notes, [cue])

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
        self.assertNotContains(page, 'name="notes"')
        self.assertEqual(self.client.post(self.url, {"action": "project", "project": row.pk, "name": "X"}).status_code, 404)

    def test_recover_sends_each_interrupted_record_back_to_its_own_queue(self):
        self.enable(registry="on")
        first = self.upload("one.txt")
        second = self.upload("two.txt")
        ArchiveRecord.objects.filter(document=first).update(status="checking")
        ArchiveRecord.objects.filter(document=second).update(status="running")
        archive.recover()
        self.assertEqual(ArchiveRecord.objects.get(document=first).status, "matching")
        self.assertEqual(ArchiveRecord.objects.get(document=second).status, "pending")

    def test_a_manager_empties_the_register_to_build_it_again(self):
        self.enable(registry="on")
        row = archive.project_for(self.kb, "Phase one", "GP-33")
        docs = [self.upload("one.txt", "Project No. GP-33\nPhase one"), self.upload("two.txt", "Project No. GP-33\nMore"),
                self.upload("three.txt", "Project No. GP-33\nQueued")]
        for index, doc in enumerate(docs):
            record = doc.archive_record
            record.status = "matching" if index == 2 else "ready"
            record.result = {"kind": "manual", "registry": {"match": row.pk, "facts": {"name": "Phase one"}}}
            record.save()
            record.projects.set([row])
        ArchiveRecord.objects.filter(document=docs[0]).update(project_locked=True)
        self.assertEqual(self.client.post(self.url, {"action": "reset"}).status_code, 302)
        self.assertEqual(ArchiveProject.objects.filter(kb=self.kb).count(), 0)
        for doc in docs:
            record = Document.objects.get(pk=doc.pk).archive_record
            # The reading stays; what it decided about the register and where it was filed do not.
            self.assertEqual((record.status, record.project_locked, record.result), ("ready", False, {"kind": "manual"}))
            self.assertEqual(list(record.projects.all()), [])
        # Nothing is compared again until it is asked for.
        self.assertFalse(archive.run_next())


class RegisterMigrationTests(TransactionTestCase):
    """The first register kept fixed columns. They become labelled fields without losing a value."""

    def test_fixed_columns_become_fields(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        owner = get_user_model().objects.create_user("curator")
        kb = KnowledgeBase.objects.create(name="Reference", slug="ref", purpose="documents", visibility="individual", created_by=owner)
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes("kb")
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor = MigrationExecutor(connection)
        executor.migrate([("kb", "0115_archiveproject_contractors")])
        old = executor.loader.project_state([("kb", "0115_archiveproject_contractors")]).apps
        old.get_model("kb", "ArchiveProject").objects.create(
            kb=old.get_model("kb", "KnowledgeBase").objects.get(pk=kb.pk), key="pab", name="PAB", code="SDL-610-00-00",
            location="BOH", period="2013", summary="Offices", suppliers=["Acme"], contractors=["Builder A"],
            aliases=["行政楼"], locked=["name", "suppliers"])
        MigrationExecutor(connection).migrate([("kb", "0116_archiveproject_fields")])
        row = ArchiveProject.objects.get(kb=kb)
        self.assertEqual(row.fields, {"施工地点": "BOH", "项目进行时间": "2013", "阶段与范围": "Offices",
                                      "施工方": ["Builder A"], "材料供应商": ["Acme"]})
        self.assertEqual((row.name, row.code, row.aliases, row.locked), ("PAB", "SDL-610-00-00", ["行政楼"], ["name", "材料供应商"]))
        self.assertEqual(ArchivePolicy.objects.filter(kb=kb).count(), 0)

    def test_compact_display_does_not_rewrite_existing_fields(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        owner = get_user_model().objects.create_user("curator")
        kb = KnowledgeBase.objects.create(name="Reference", slug="ref", purpose="documents", visibility="individual", created_by=owner)
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes("kb")
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        MigrationExecutor(connection).migrate([("kb", "0117_archive_project_sources")])
        old = MigrationExecutor(connection).loader.project_state([("kb", "0117_archive_project_sources")]).apps
        original = old.get_model("kb", "ArchiveProject").objects.create(
            kb=old.get_model("kb", "KnowledgeBase").objects.get(pk=kb.pk), key="pab", name="PAB", code="SDL-610-00-00",
            fields={"材料供应商": "中国京冶工程技术有限公司 CHINA JINGYE ENGINEERING CORPORATION LIMITED；A&FE",
                    "材料": "螺栓 ASTM A325", "阶段": "施工阶段 Phase II",
                    "项目名": "PAB", "阶段与范围": "后勤区安防平面图施工图。另含呼叫中心装修图", "施工地点": "BOH（后勤区）"},
            locked=["name", "施工地点"])
        MigrationExecutor(connection).migrate([("kb", "0118_register_concise")])
        row = ArchiveProject.objects.get(kb=kb)
        self.assertEqual(row.fields, original.fields)
        self.assertEqual(row.locked, ["name", "施工地点"])
