from unittest.mock import patch, Mock
from pathlib import Path
from django.test import TransactionTestCase
from django.urls import reverse
from kb.tests.test_document_cleanup import CleanupFixtures
from kb.models import Document, DocumentCleanup
from kb import pipeline, keyword_index
from kb.deletion_visibility import document_visible, visible_results
from kb.document_cleanup import run_cleanup
from threading import Event
from reportlab.pdfgen import canvas
from kb.pdf_pages import PdfPages


class MediaCoverageTests(CleanupFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.ef = Mock(chunk_size=4)
        self.ef.embed_documents.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        self.ef.embed_contents.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        self.enterContext(patch("kb.pipeline._embeddings", return_value=self.ef))
        self.enterContext(
            patch(
                "kb.pipeline.embedding_settings",
                return_value={
                    "model": "fixture",
                    "base_url": "http://localhost/v1",
                    "dimensions": 2,
                    "api_key": "",
                },
            )
        )

    def pdf(self):
        self.doc.file_type = "pdf"
        self.doc.original_name = "fixture.pdf"
        self.doc.status = "completed"
        self.doc.md_content = "PAGE1 visible"
        self.doc.page_embed = True
        self.doc.save()
        c = canvas.Canvas(self.doc.file.path)
        c.drawString(83, 221, "PAGE1 visible")
        c.showPage()
        c.circle(120, 150, 50, fill=1)
        c.showPage()
        c.rect(200, 200, 44, 22, fill=1)
        c.showPage()
        c.save()
        with PdfPages(self.doc.file.path) as d:
            self.assertEqual(len(d), 3)
        return [
            {"page_idx": 0, "type": "text", "text": "PAGE1 visible"},
            {"page_idx": 1, "type": "image", "img_path": "images/test.jpg"},
            {"page_idx": 2, "type": "header", "text": "PAGE3"},
        ]

    def col(self):
        with pipeline.closing_chroma(pipeline.chroma_client(self.kb.slug)) as client:
            return client.get_collection(
                pipeline._chroma_collection_name(self.kb.slug), embedding_function=None
            ).get(include=[])["ids"]

    def test_blank_pages(self):
        cl = self.pdf()
        with patch("kb.provenance.load_content_list", return_value=cl):
            pipeline.process_document(self.doc.pk)
        self.doc.refresh_from_db()
        result = self.col()
        self.assertEqual(sum(x.startswith("page-") for x in result), 3)
        self.assertEqual(self.doc.media_coverage["rendered"], 3)

    def test_historical_audit_is_read_only_until_queued_then_repairs_only_missing_page(self):
        from django.core.management import call_command
        from io import StringIO
        import json
        from kb.media_coverage import drain

        cl = self.pdf()
        with patch("kb.provenance.load_content_list", return_value=cl):
            pipeline.process_document(self.doc.pk)
        self.doc.refresh_from_db()
        before = self.doc.chunk_count
        source_version = self.doc.updated_at
        Document.objects.filter(pk=self.doc.pk).update(media_coverage={})
        with pipeline.closing_chroma(pipeline.chroma_client(self.kb.slug)) as client:
            client.get_collection(
                pipeline._chroma_collection_name(self.kb.slug), embedding_function=None
            ).delete(ids=[f"page-{self.doc.pk}-1"])
        self.ef.reset_mock()
        for enqueue in (False, True):
            output = StringIO()
            call_command("audit_index_coverage", kb=self.kb.slug, queue_media=enqueue, stdout=output)
            stats = json.loads(output.getvalue())
            self.assertEqual(stats["queued"], int(enqueue))
            self.assertEqual((stats["pages_expected"], stats["pages_verified"]), (3, 2))
            self.doc.refresh_from_db()
            self.assertEqual(bool(self.doc.media_retry_at), enqueue)
            self.ef.embed_contents.assert_not_called()
        drain()
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.chunk_count, before)
        self.assertEqual(self.doc.updated_at, source_version)
        self.assertEqual(self.doc.media_coverage["missing"], 0)
        self.ef.embed_documents.assert_not_called()
        self.assertEqual(len(self.ef.embed_contents.call_args.args[0]), 1)
        self.assertIn(f"page-{self.doc.pk}-1", self.col())

    def test_hidden_document_statuses_do_not_dilute_dashboard_percentages(self):
        from dashboard.views import _doc_status_bars

        for status in ["disabled", "superseded", "completed"]:
            Document.objects.create(kb=self.kb, original_name=status, status=status)
        state = _doc_status_bars(self.user)
        self.assertEqual(state["total"], 2)
        self.assertEqual(sum(row["pct"] for row in state["bars"]), 100)

    def test_locked_file(self):
        self.doc.status = "completed"
        self.doc.md_content = "old gear bearing"
        self.doc.save()
        pipeline.run_indexing(
            self.doc.md_content,
            self.kb.slug,
            self.doc.original_name,
            doc_id=self.doc.pk,
        )
        stored = Document._meta.get_field("file").storage
        with patch.object(stored, "delete", side_effect=PermissionError("in use")):
            self.remove()
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        new = Document.objects.create(
            kb=self.kb,
            original_name=self.doc.original_name,
            file_type="txt",
            status="completed",
            md_content="new gear bearing",
        )
        pipeline.run_indexing(new.md_content, self.kb.slug, new.original_name, doc_id=new.pk)
        self.assertTrue(document_visible(new))
        self.assertTrue(job.index_cleaned)
        self.assertEqual(len(keyword_index.search(self.kb.slug, "bearing")), 1)
        self.assertTrue(run_cleanup(job.pk))

    def test_page_toggle(self):
        cl = self.pdf()
        self.kb.purpose = "documents"
        self.kb.save()
        started, proceed, finished = Event(), Event(), Event()

        def controlled_worker(fn):
            def wrapped():
                try:
                    fn()
                finally:
                    finished.set()

            return wrapped

        def embed(texts):
            started.set()
            proceed.wait(5)
            return [[1.0, 2.0] for _ in texts]

        self.ef.embed_contents.side_effect = embed
        with (
            patch("kb.provenance.load_content_list", return_value=cl),
            patch("kb.personal_services.scoped_worker", side_effect=controlled_worker),
        ):
            pipeline._page_embed_async(str(self.doc.pk))
            self.assertTrue(started.wait(3))
            try:
                res = self.client.post(
                    reverse("kb:doc_page_embed", args=[self.kb.slug, self.doc.pk]),
                    {"enable": "0"},
                )
                self.assertTrue(res.json()["ok"])
            finally:
                proceed.set()
                self.assertTrue(finished.wait(5))
        self.doc.refresh_from_db()
        result = [x for x in self.col() if x.startswith("page-")]
        rows = [{"source": self.doc.original_name, "chunk_id": x} for x in result]
        self.assertFalse(self.doc.page_embed)
        self.assertEqual(len(result), 0)
        self.assertEqual(self.doc.chunk_count, 0)
        self.assertFalse(visible_results(rows, slug=self.kb.slug))

    def test_embedded_image_failure(self):
        from kb.tests.test_document_formats import docx_payload

        self.kb.purpose = "documents"
        self.kb.save()
        raw = docx_payload(
            '<w:p><w:r><w:t>Inspection details</w:t><a:blip r:embed="rId1"/></w:r></w:p>',
            {
                "word/_rels/document.xml.rels": '<Relationships><Relationship Id="rId1" Target="media/pic.png"/></Relationships>',
                "word/media/pic.png": b"fixture-image-payload" * 4096,
            },
        )
        Path(self.doc.file.path).write_bytes(raw)
        self.doc.file_type = "docx"
        self.doc.original_name = "test.docx"
        self.doc.save()
        self.ef.embed_contents.side_effect = TimeoutError("image api down")
        self.ef._embed_raw.side_effect = TimeoutError("image api down")
        pipeline.process_document(self.doc.pk)
        self.doc.refresh_from_db()
        self.assertTrue(self.ef.embed_contents.called and self.ef._embed_raw.called)
        result = self.col()
        self.assertEqual(self.doc.status, "completed")
        self.assertEqual(self.doc.media_coverage["missing"], 1)
        self.assertIsNotNone(self.doc.media_retry_at)
        self.assertEqual(len(result), 1)
        with patch("kb.ingestion.start") as wake:
            retry = self.client.post(
                reverse("kb:doc_retry", args=[self.kb.slug, self.doc.pk]),
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(retry.status_code, 200)
        wake.assert_called_once()
        self.ef.embed_contents.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
        text_calls = self.ef.embed_documents.call_count
        from kb.media_coverage import drain

        drain()
        drain()
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.media_coverage["missing"], 0)
        self.assertEqual(self.doc.media_coverage["indexed"], 1)
        self.assertIsNone(self.doc.media_retry_at)
        self.assertEqual(self.doc.chunk_count, 2)
        self.assertEqual(self.ef.embed_documents.call_count, text_calls)
        self.assertEqual(len(self.col()), 2)
