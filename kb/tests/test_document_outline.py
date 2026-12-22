import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from reportlab.pdfgen import canvas

from kb.agent import _build_agent
from kb.document_outline import document_index, reader_target, source_query
from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.provenance import persist_content_list
from kb.publication import validate_sources, visible_citations
from kb.tracker import run_extraction
from kb.tracker_record_research import Research
from kb.tracker_record_sources import RecordSources


def bookmarked_pdf():
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    for i, title in enumerate(["Cover", "Maintenance", "Exceptions", "Appendix"]):
        pdf.bookmarkPage(str(i))
        if i in (1, 3):
            pdf.addOutlineEntry(title, str(i))
        pdf.drawString(50, 700, title)
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


class DocumentOutlineTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root))
        self.owner = get_user_model().objects.create_user("outline-owner")
        self.kb = KnowledgeBase.objects.create(name="Manuals", slug="test-outlines", visibility="individual",
                                               created_by=self.owner)
        self.doc = Document.objects.create(kb=self.kb, file_type="pdf", original_name="Guide.pdf", status="completed",
                                           md_content="Maintenance\nExceptions\nAppendix\nLimit 42 mm")
        self.doc.file.save("guide.pdf", ContentFile(bookmarked_pdf()))
        self.blocks = [
            {"page_idx": 0, "type": "text", "text": "Cover"},
            {"page_idx": 1, "type": "text", "text": "Maintenance", "text_level": 1},
            {"page_idx": 1, "type": "text", "text": "See the appendix for the special units."},
            {"page_idx": 2, "type": "text", "text": "## Exceptions"},
            {"page_idx": 3, "type": "text", "text": "Appendix", "text_level": 1},
            {"page_idx": 3, "type": "text", "text": "Limit 42 mm", "bbox": [50, 60, 550, 90]},
        ]
        persist_content_list(self.doc.pk, self.blocks)
        self.client.force_login(self.owner)

    def test_chat_preview_rechecks_selected_passage_and_revision(self):
        idx = document_index(self.doc)
        url = reverse('kb:source_focus', args=[self.doc.pk])
        params = {'target': 'p.3', 'v': idx['revision'], 'h': 'Limit 42 mm'}
        data = self.client.get(url, params).json()
        self.assertEqual(data['source_pages'], [3])
        self.assertEqual(data['blocks'][0]['bbox'], [50, 60, 550, 90])
        self.assertIn('passage=3', data['original_url'])
        self.assertEqual(self.client.get(url, dict(params, h='Unrelated text')).status_code, 404)
        self.assertEqual(self.client.get(url, dict(params, v='stale')).status_code, 404)

    def test_cached_ocr_failure_notice_does_not_change_source_symbols(self):
        from kb.md2html import md_to_html
        old = ("> ⚠️ **本页 OCR 未完成，内容未能识别**（timeout）。请查看原文第 3 页。\n"
               "> OCR did not finish this page, so its content is missing. See page 3 of the original.")
        self.doc.md_content = "⚠️ Original caution\n\n" + old
        self.doc.html_content = md_to_html(self.doc.md_content)
        self.doc.save(update_fields=["md_content", "html_content"])
        body = self.client.get(reverse("kb:document_html", args=[self.doc.pk])).context["html_body"]
        self.assertIn("⚠️ Original caution", body)
        self.assertNotIn("⚠️ <strong>", body)
        self.assertIn("本页 OCR 未完成，内容未能识别", body)
        self.assertIn("See page 3 of the original.", body)
        self.doc.refresh_from_db()
        self.assertIn(old, self.doc.md_content)

    def test_hybrid_directory_older_pdf_cache_and_unpaged_markdown(self):
        tree = document_index(self.doc)
        self.assertEqual([(n["title"], n["page"], n["end_page"], n["depth"]) for n in tree["nodes"]],
                         [("Maintenance", 2, 3, 1), ("Exceptions", 3, 3, 2), ("Appendix", 4, 4, 1)])
        with patch("kb.document_outline._inputs", side_effect=AssertionError("parsed twice")):
            self.assertEqual(document_index(self.doc), tree)
        # No saved OCR for an older native PDF: bookmark destinations and page text remain available.
        from kb.provenance import _meta_dir
        (_meta_dir(self.doc.pk) / "content_list.json").unlink()
        native = document_index(self.doc)
        self.assertEqual(native["units"][3]["text"], "Appendix")
        self.assertNotEqual(native["revision"], tree["revision"])
        plain = Document.objects.create(kb=self.kb, status="completed", file_type="md", original_name="sheet.md",
                    md_content="# Overview\n~~~\n# inside a fence\n~~~\n## Service\nUse the proper revision.")
        idx = document_index(plain)
        self.assertEqual([(n["title"], n["page"], n["depth"]) for n in idx["nodes"]],
                         [("Overview", None, 1), ("Service", None, 2)])
        self.assertContains(self.client.get(reverse("kb:document_html", args=[plain.pk])), "data-doc-outline")

    def test_agent_reads_disjoint_pages_checks_sources_and_rejects_updated_layout(self):
        evidence, citations = [], []
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "outline-test", {}, 4, None, citations=citations, evidence=evidence,
                         relationship_user_id=self.owner.pk, allowed_kb_slugs=[self.kb.slug])
        tools = {t.__name__: t for t in create.call_args.kwargs["tools"]}
        args = dict(kb_slug=self.kb.slug, source=str(self.doc.pk))
        tree = json.loads(tools["kb_document_outline"](**args))
        args["revision"] = tree["revision"]
        res = json.loads(tools["kb_section_passages"](**args, pages=[2, 4]))
        ids = [c["candidate_id"] for c in res["candidates"]]
        self.assertEqual(len(ids), 2)
        self.assertEqual(citations, [])
        self.assertIn("error", json.loads(tools["kb_select_evidence"](ids)))
        read = json.loads(tools["kb_read_chunks"](ids))
        self.assertIn("42 mm", read["chunks"][1]["text"])
        self.assertEqual(json.loads(tools["kb_select_evidence"](ids))["selected_chunks"], 2)
        self.assertEqual([s["page"] for s in citations[0]["page_sources"]], [2, 4])
        self.assertTrue(validate_sources(evidence, self.owner.pk))
        self.assertTrue(visible_citations(citations, self.owner))
        card = json.loads(tools["kb_show_value"](ids[-1], "Limit", 42, "Limit 42 mm", "mm"))
        self.assertIn("chart", card)
        self.assertTrue(visible_citations(citations, self.owner))
        ref = citations[0]["page_sources"][1]
        dest = self.client.get(reverse("kb:document_html", args=[self.doc.pk]) + "?" + source_query(ref))
        self.assertEqual(dest.context["passage_target"]["page"], 4)
        outsider = get_user_model().objects.create_user("outline-other")
        self.assertFalse(validate_sources(evidence, outsider.pk))
        persist_content_list(self.doc.pk, self.blocks[:-1])
        self.assertFalse(validate_sources(evidence, self.owner.pk))
        self.assertFalse(visible_citations(citations, self.owner))
        self.assertIn("error", json.loads(tools["kb_select_evidence"](ids)))
        self.assertIn("已更新", tools["kb_section_passages"](**args, section="s1"))
        self.assertTrue(reader_target(document_index(self.doc), {"passage":"3", "v":ref["revision"]})["stale"])

    def test_outline_tools_check_record_members_before_returning_previews(self):
        tr = KbTracker.objects.create(kb=self.kb, enabled=True)
        item = TrackerItem.objects.create(tracker=tr, name="My group")
        row = TrackerRow.objects.create(tracker=tr, item=item, status="done")
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "record-outline", {}, 4, None, relationship_user_id=self.owner.pk,
                         allowed_kb_slugs=[self.kb.slug], search_scope={"kb":self.kb.slug, "row":row.pk})
        tools = {t.__name__: t for t in create.call_args.kwargs["tools"]}
        self.assertNotIn("sections", tools["kb_document_outline"](self.kb.slug, str(self.doc.pk)))
        self.doc.tracker_item = item
        self.doc.save(update_fields=["tracker_item"])
        self.assertIn("sections", tools["kb_document_outline"](self.kb.slug, str(self.doc.pk)))


    def test_deleting_source_expires_its_derived_passages_after_commit(self):
        from kb.provenance import _meta_dir
        document_index(self.doc)
        cached = _meta_dir(self.doc.pk) / "outline.json"
        with self.captureOnCommitCallbacks(execute=True):
            self.doc.delete()
            self.assertTrue(cached.exists())
        self.assertFalse(cached.exists())

    def test_folder_manual_can_open_its_own_childs_pages(self):
        from kb.outline_tools import outline_tools
        self.kb.is_folder = True
        self.kb.save(update_fields=["is_folder"])
        child = KnowledgeBase.objects.create(name="Guide", slug="guide-child", parent=self.kb)
        Document.objects.filter(pk=self.doc.pk).update(kb=child)
        open_outline, _ = outline_tools(lambda kb: kb.pk == child.pk, None)
        outline = json.loads(open_outline(self.kb.slug, self.doc.original_name))
        self.assertEqual(outline["kb_slug"], child.slug)
        self.assertEqual(outline["sections"][-1]["page"], 4)


class TrackerPageEvidenceTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root))
        self.owner = get_user_model().objects.create_user("evidence-owner")
        self.kb = KnowledgeBase.objects.create(name="Records", slug="evidence-rows", visibility="individual",
                                               created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True,
                                               fields=[{"label":"Lot"}, {"label":"Result"}])
        self.item = TrackerItem.objects.create(tracker=self.tracker, name="Inspection")
        self.short = Document.objects.create(kb=self.kb, tracker_item=self.item, original_name="Certificate.txt",
                        file_type="txt", status="completed", md_content="Lot A-91")
        texts = [f"## Stage {i}\n" + "Routine observations. " * 70 for i in range(1, 33)]
        texts[17] = "## Central results\nResult: MIDDLE-PASS"
        self.long = Document.objects.create(kb=self.kb, tracker_item=self.item, original_name="Report.pdf",
                        file_type="pdf", status="completed", md_content="\n".join(texts))
        persist_content_list(self.long.pk, [{"page_idx": i, "type":"text", "text":t} for i, t in enumerate(texts)])
        self.client.force_login(self.owner)

    def replies(self, system, data, **kwargs):
        documents = json.loads(data[0]["content"])["documents"]
        cells = []
        for label, value in [("Lot", "A-91"), ("Result", "MIDDLE-PASS")]:
            doc = next(d for d in documents if value in d["ocr_text"])
            cells.append({"field": label, "value": value, "document": doc["title"]})
        return {"done":True,"updates":cells}

    def test_grouped_fields_link_to_the_named_files_through_manual_review(self):
        with patch("kb.tracker_record_research.invoke", side_effect=self.replies) as llm:
            self.assertTrue(run_extraction(self.short.pk))
            self.assertEqual(llm.call_count, 1)
        row = self.tracker.rows.get()
        self.assertEqual(row.values, {"Lot":"A-91", "Result":"MIDDLE-PASS"})
        file_ref = {"doc_id": str(self.long.pk)}
        self.assertEqual(row.field_sources["Result"], [file_ref])
        self.assertEqual(row.field_sources["Lot"][0]["doc_id"], str(self.short.pk))
        url = reverse("kb:tracker", args=[self.kb.slug])
        self.assertContains(self.client.get(url), "Report.pdf")
        payload = self.client.get(reverse("kb:tracker_kb_data", args=[self.kb.slug]),
                                  {"kind":"record", "row":row.pk}).json()
        link = payload["field_sources"]["Result"][0]
        self.assertEqual((link["name"], link["url"]), ("Report.pdf", reverse("kb:document_html", args=[self.long.pk])))
        self.client.post(url, {"action":"cell_edit", "row_id":row.pk, "field":"Result", "value":"Reviewed"})
        row.refresh_from_db()
        self.assertIsNone(row.field_sources["Result"])
        row.status = "pending"
        row.save(update_fields=["status"])
        with patch("kb.tracker_record_research.invoke", side_effect=self.replies):
            self.assertTrue(run_extraction(self.short.pk))
        row.refresh_from_db()
        self.assertEqual((row.values["Result"], row.status), ("Reviewed", "proposed"))
        self.assertEqual(row.proposed_sources["Result"], [file_ref])
        self.client.post(url, {"action":"row_confirm","row_id":row.pk,"choices":json.dumps({"Result":"new"})})
        row.refresh_from_db()
        self.assertEqual((row.field_sources["Result"], row.values["Result"]), ([file_ref], "MIDDLE-PASS"))

    def research(self):
        row = TrackerRow.objects.create(tracker=self.tracker,item=self.item)
        return Research(RecordSources(self.tracker, row, self.short), self.short)

    def test_legacy_field_sources_only_show_one_attachment_in_the_table_and_review(self):
        old = {"doc_id": str(self.long.pk), "kind": "passage", "page": 7, "quote": "PRIVATE-LEGACY-EXCERPT"}
        second = {**old, "doc_id": str(self.short.pk)}
        row = TrackerRow.objects.create(tracker=self.tracker, item=self.item, status="proposed",
                    values={"Result":"Pass"}, proposed_values={"Result":"Review pending"},
                    field_sources={"Lot":37, "Result":[{**old, "doc_id":"unrelated"}, old, second]},
                    proposed_sources={"Result":[second, old]})
        html = self.client.get(reverse("kb:tracker", args=[self.kb.slug]))
        self.assertNotContains(html, old["quote"])
        record = self.client.get(reverse("kb:tracker_kb_data", args=[self.kb.slug]),
                                 {"kind":"record", "row":row.pk, "status":"proposed"})
        self.assertNotContains(record, old["quote"])
        def link(doc):
            return {"name":doc.original_name, "url":reverse("kb:document_html", args=[doc.pk])}
        payload = record.json()
        self.assertEqual(payload["field_sources"], {"Result":[link(self.long)]})
        self.assertEqual(payload["review"]["old_sources"], payload["field_sources"])
        self.assertEqual(payload["review"]["new_sources"], {"Result":[link(self.short)]})
        self.client.post(reverse("kb:tracker", args=[self.kb.slug]),
                         {"action":"row_confirm", "row_id":row.pk, "choices":json.dumps({"Result":"new"})})
        row.refresh_from_db()
        self.assertEqual(row.field_sources, {"Result":[{"doc_id":str(self.short.pk)}]})

    def test_older_model_citations_never_block_a_generated_value(self):
        r = self.research()
        document = next(d for d in r.attachments() if d["document"] == str(self.long.pk))
        self.assertIn("MIDDLE-PASS", document["ocr_text"])
        self.assertNotIn("id", document)
        row = {"field":"Result", "value":"Inspection passed", "evidence":["E999"], "quotes":{"E999":"unseen quote"}}
        self.assertEqual(r.accept([row], self.tracker.fields, {}), ({"Result":"Inspection passed"}, {}))

    def test_unknown_ambiguous_or_out_of_scope_file_names_do_not_block_a_field(self):
        Document.objects.create(kb=self.kb, tracker_item=self.item, original_name=self.short.original_name,
                                md_content="Lot B-44", status="completed")
        Document.objects.create(kb=self.kb, original_name="unrelated.txt", status="completed")
        r = self.research()
        for name in ("unrelated.txt", self.short.original_name, "unknown", ["two", "names"]):
            with self.subTest(name=name):
                row = {"field":"Lot", "value":"A-91 / B-44", "document":name}
                self.assertEqual(r.accept([row], self.tracker.fields, {}), ({"Lot":"A-91 / B-44"}, {}))
