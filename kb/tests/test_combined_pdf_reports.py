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

from kb import pdf_reports
from kb.chat_scope import contains_source
from kb.document_outline import document_index
from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow, TrackerSheet
from kb.provenance import persist_content_list
from kb.tracker import _queue_backfill, run_extraction
from kb.tracker_query import TrackerQuery
from kb.tracker_sheet_ingestion import run_next


def inspection_pages(count=3):
    pages = [
        ["Inspection reports", "Contents: inspections 001 through 003"],
        ["Inspection report 001", "Asset: North", "Inspection checks and observations"],
        ["Inspection report 001 (continued)", "Reading: 4", "Signed by Lee"],
        ["Inspection report 002", "Asset: West", "Reading: 5", "Signed by Li",
         "Inspection report 003", "Asset: East"],
        ["Inspection report 003 (continued)", "Reading: 6", "Signed by Chen"],
    ]
    for number in range(4, count + 1):
        pages.append([f"Inspection report {number:03}", f"Asset: asset {number}", f"Reading: {number+3}"])
    return pages


def pdf_file(pages):
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    for page in pages:
        text = pdf.beginText(58, 765)
        text.setLeading(24)
        for line in page:
            text.textLine(line)
        pdf.drawText(text)
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def model_reply(prompt, data):
    if prompt == pdf_reports.STRUCTURE:
        return {"structure": "Start at Inspection report plus ID. Repeated IDs continue the same report."}
    if prompt == pdf_reports.BOUNDARIES:
        return {"complete": True, "starts": [{"line": n} for n, _, text in data["target"]
                if text.startswith("Inspection report ") and not text.endswith("(continued)")]}
    if prompt == pdf_reports.REPORT_FIELDS:
        body = data["text"].splitlines()
        reading = next(line.split(": ")[1] for line in body if line.startswith("Reading:"))
        return {"values": {"ID": body[0].split()[-1], "Reading": int(reading)}}
    raise AssertionError(prompt)


class CombinedPdfTests(TestCase):
    def test_report_fields_accept_paraphrases_and_leave_unknown_fields_empty(self):
        fields = [{"label":"摘要"}, {"label":"复核人"}]
        with patch("kb.pdf_reports.invoke", return_value={"values":{"摘要":"设备已恢复运行"}}):
            record = pdf_reports.extract_report([pdf_reports.Line(0, 1, "修复后试运行正常")], fields, "")
        self.assertEqual(record, {"values":{"摘要":"设备已恢复运行", "复核人":None}})

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=root))
        self.user = get_user_model().objects.create_user("pdf-owner")
        self.kb = KnowledgeBase.objects.create(name="Inspection forms", slug="reports", visibility="individual",
                                               is_folder=True, created_by=self.user)
        self.client.force_login(self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"ID"}, {"label":"Reading"}])
        self.design = {"name":"Inspections","source":"documents","grain":"One inspection",
                       "fields":[{"label":"ID","type":"text"},{"label":"Reading","type":"number"}],
                       "view":{"kind":"detail"}}
        self.url = reverse("kb:tracker_sheets", args=[self.kb.slug])

    def upload(self, count=3, *, split=True):
        pages = inspection_pages(count)
        with patch("kb.pipeline.process_document_async"):
            result = self.client.post(reverse("kb:manage_detail", args=[self.kb.slug]), {
                "file": ContentFile(pdf_file(pages), name="Inspections.pdf"), "split_pdf_reports": "1" if split else "0"
            }, headers={"X-Requested-With":"XMLHttpRequest"})
        self.assertEqual(result.status_code, 200, result.content)
        doc = Document.objects.get(pk=result.json()["doc_id"])
        # Stored layout and raw Markdown need not have identical separators.
        doc.md_content = "\n\n".join(line for page in pages for line in page)
        doc.status = "completed"
        doc.save()
        persist_content_list(doc.pk, [{"type":"text","page_idx":i,"text":line}
                                     for i, page in enumerate(pages) for line in page])
        return doc

    def apply_design(self, doc, **options):
        result = self.client.post(self.url, {"action":"apply", "documents":[str(doc.pk)],
            "definition":{**self.design, **options}}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        return TrackerSheet.objects.get(pk=result.json()["sheet"]["id"])

    def test_dozen_reports_cross_page_and_share_page_without_duplicate_records(self):
        doc = self.upload(42)
        with patch("kb.pdf_reports.invoke", side_effect=model_reply) as ai:
            self.assertTrue(run_extraction(doc.pk))
            self.assertFalse(run_extraction(doc.pk))
            sheet = self.apply_design(doc)
            self.assertTrue(run_next())
        scans = [args[1] for args, _ in ai.call_args_list if args[0] == pdf_reports.BOUNDARIES]
        self.assertGreater(len(scans), 1)
        targets = [n for batch in scans for n, _, _ in batch["target"]]
        self.assertEqual(targets, list(range(1, 1 + len(pdf_reports.report_lines(document_index(doc))))))
        samples = [args[1]["sample"] for args, _ in ai.call_args_list if args[0] == pdf_reports.STRUCTURE]
        self.assertEqual(len(samples), 1)
        self.assertIn("第 44 页", samples[0])
        self.assertNotIn("asset 12", samples[0])
        rows = list(self.tracker.rows.order_by("report_number"))
        self.assertEqual([r.values["ID"] for r in rows], [f"{n:03}" for n in range(1,43)])
        self.assertEqual([(r.report_source["page"],r.report_source["end_page"]) for r in rows[:3]], [(2,3),(4,4),(4,5)])
        self.assertEqual([r.values["Reading"] for r in rows[:3]], ["4","5","6"])
        self.assertTrue(contains_source(self.user, rows[1].pk, doc, text="Asset: West\nReading: 5"))
        self.assertFalse(contains_source(self.user, rows[1].pk, doc, text="Asset: East"))
        page = self.client.get(reverse("kb:tracker", args=[self.kb.slug]))
        self.assertEqual([r["id"] for r in page.context["rows"][:3]], [row.pk for row in rows[:3]])
        self.assertContains(page, rows[0].record_name)
        q = TrackerQuery(lambda kb: True)
        result = q.lookup(kb_slug=self.kb.slug, metrics=[{"op":"sum","field":"Reading","as":"total"}])
        self.assertEqual(result["total_matched"], 42)
        self.assertEqual(result["groups"][0]["metrics"]["total"], sum(range(4,46)))
        grid = self.client.get(self.url, {"action":"data","sheet":sheet.pk}).json()["grid"]
        self.assertIn("passage=", grid["rows"][1]["url"])
        self.assertIn("第 4 页", grid["rows"][1]["source"])

    def test_failure_retries_only_unfinished_report_and_preserves_manual_value(self):
        doc = self.upload()
        def fail_middle(prompt, data):
            if prompt == pdf_reports.REPORT_FIELDS and data["text"].startswith("Inspection report 002"):
                raise ValueError("temporary error")
            return model_reply(prompt, data)
        with patch("kb.pdf_reports.invoke", side_effect=fail_middle):
            run_extraction(doc.pk)
        rows = self.tracker.rows.order_by("report_number")
        self.assertEqual(list(rows.values_list("status",flat=True)), ["done","failed","done"])
        self.assertEqual(_queue_backfill(self.tracker.pk), [doc.pk])
        with patch("kb.pdf_reports.invoke", side_effect=model_reply) as model:
            self.assertTrue(run_extraction(doc.pk))
            self.assertEqual(model.call_count, 1)
        self.assertEqual(rows.count(), 3)
        saved = rows.first()
        TrackerRow.objects.filter(pk=saved.pk).update(status="pending", values={"ID":"corrected","Reading":"4"})
        with patch("kb.pdf_reports.invoke", side_effect=model_reply):
            run_extraction(doc.pk)
        saved.refresh_from_db()
        self.assertEqual((saved.status, saved.values["ID"], saved.proposed_values["ID"]), ("proposed","corrected","001"))
        self.assertFalse(_queue_backfill(self.tracker.pk))

    def test_incomplete_boundary_batch_is_split_before_saving_any_markers(self):
        doc = self.upload(15)
        def limited_reply(prompt, data):
            if prompt == pdf_reports.BOUNDARIES and len(data["target"]) > 14:
                return {"complete":False,"starts":[{"line":1,"quote":"Inspection reports"}]}
            return model_reply(prompt, data)
        with patch("kb.pdf_reports.invoke", side_effect=limited_reply):
            lines, sections = pdf_reports.report_sections(doc)
        self.assertEqual([lines[s["start"]].text for s in sections],
                         [f"Inspection report {n:03}" for n in range(1,16)])

    def test_enabling_tracker_after_upload_then_adding_fields_keeps_record_ids(self):
        self.tracker.set_enabled(False)
        doc = self.upload()
        self.tracker.fields = []
        self.tracker.save()
        self.tracker.set_enabled(True)
        with patch("kb.pdf_reports.invoke", side_effect=model_reply) as model:
            self.assertEqual(_queue_backfill(self.tracker.pk, reports_only=True), [doc.pk])
            self.assertTrue(run_extraction(doc.pk))
            self.assertNotIn(pdf_reports.REPORT_FIELDS, [args[0] for args, _ in model.call_args_list])
        ids = list(self.tracker.rows.order_by("report_number").values_list("pk", flat=True))
        self.tracker.fields = [{"label":"ID"},{"label":"Reading"}]
        self.tracker.schema_version += 1
        self.tracker.save()
        self.assertEqual(_queue_backfill(self.tracker.pk, reports_only=True), [doc.pk])
        # An OCR sidecar can be regenerated without changing any report's actual text.
        doc.md_content += "\n"
        doc.save(update_fields=["md_content"])
        with patch("kb.pdf_reports.invoke", side_effect=model_reply):
            self.assertTrue(run_extraction(doc.pk))
        rows = self.tracker.rows.order_by("report_number")
        self.assertEqual(list(rows.values_list("pk",flat=True)), ids)
        self.assertEqual([r.values["ID"] for r in rows], ["001","002","003"])

    def test_reference_preview_fills_each_split_report_using_its_own_lines(self):
        from kb.tracker_reference_config import save

        doc = self.upload()
        save(self.tracker, self.user, {"pdf_images": True})
        def fill(system, data, **kwargs):
            task = json.loads(data[0]["content"])
            lines = task["documents"][0]["ocr_text"].splitlines()
            headings = [line for line in lines if line.startswith("Inspection report ") and not line.endswith("(continued)")]
            self.assertEqual(len(headings), 1)
            identifier = headings[0].split()[-1]
            return {"done": True, "updates": [{"field":"ID", "value":identifier}]}

        with patch("kb.pdf_reports.invoke", side_effect=model_reply), patch("kb.tracker_record_research.invoke", side_effect=fill) as model:
            response = self.client.post(self.url, {"action":"preview", "source":"documents", "documents":[str(doc.pk)],
                "definition":{**self.design, "split_pdf_reports":True}}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        examples = response.json()["examples"]
        self.assertEqual([row["values"]["ID"] for row in examples], ["001", "002", "003"])
        self.assertTrue(all(set(row) == {"source", "document", "url", "values"} for row in examples))
        self.assertTrue(all("h=" not in row["url"] for row in examples))
        self.assertEqual(model.call_count, 3)

    def test_existing_pdf_design_mode_samples_then_extracts_and_retry_is_atomic(self):
        doc = self.upload(split=False)
        def design_reply(prompt, data):
            self.assertEqual(data["report_pdfs"], [str(doc.pk)])
            self.assertIn("第 4 页", data["references"][0]["text"])
            return {"definition": self.design, "examples":[{"source":str(doc.pk),"values":{"ID":"002","Reading":5}}]}
        with patch("kb.tracker_sheets.invoke", side_effect=design_reply):
            result = self.client.post(self.url, {"action":"suggest","source":"documents","documents":[str(doc.pk)],
                "split_pdf_reports":True}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(result.json()["definition"]["split_pdf_reports"])
        sheet = self.apply_design(doc, split_pdf_reports=True)
        def bad_marker(prompt, data):
            if prompt == pdf_reports.BOUNDARIES:
                return {"complete":True, "starts":[{"line":999,"quote":"invented"}]}
            return model_reply(prompt, data)
        with patch("kb.pdf_reports.invoke", side_effect=bad_marker):
            run_next()
        source = sheet.sources.get()
        self.assertEqual(source.status, "failed")
        self.assertFalse(source.entries.exists())
        self.assertFalse(Document.objects.get(pk=doc.pk).pdf_report_map)
        self.client.post(self.url, {"action":"retry","sheet":sheet.pk}, content_type="application/json")
        with patch("kb.pdf_reports.invoke", side_effect=model_reply):
            run_next()
        self.assertEqual(source.entries.count(), 3)
        self.assertFalse(doc.split_pdf_reports)
        with patch("kb.tracker._llm_invoke", return_value='{"ID":"original","Reading":0}'):
            self.assertTrue(run_extraction(doc.pk))
        self.assertEqual(self.tracker.rows.get().report_number, 0)
