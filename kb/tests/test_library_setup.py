"""Guided creation must configure the real upload and indexing paths."""
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook
from PIL import Image

from kb import pipeline, tracker
from kb.models import Document, KbTracker, KnowledgeBase
from kb.tests.pdf_samples import build_pdf


class GuidedLibraryTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=Path(root)))
        self.owner = get_user_model().objects.create_user('wizard-owner')
        self.client.force_login(self.owner)

    def create(self, purpose, **options):
        response = self.client.post(reverse('kb:manage_list'), {
            'action': 'create_kb', 'name': purpose, 'access_level': 'individual',
            'purpose': purpose, **options,
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200, response.content)
        kb = KnowledgeBase.objects.get(slug=response.json()['slug'])
        self.assertEqual(kb.purpose, purpose)
        return kb

    def upload(self, kb, filename, contents, **options):
        with patch('kb.pipeline.process_document_async') as enqueue:
            response = self.client.post(reverse('kb:manage_detail', args=[kb.slug]), {
                'file': SimpleUploadedFile(filename, contents), **options,
            }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(response.json()['ok'], response.content)
        doc = Document.objects.get(pk=response.json()['doc_id'])
        self.assertEqual(doc.kb.parent_id, kb.pk)
        self.assertEqual(doc.kb.purpose, kb.purpose)
        enqueue.assert_called_once_with(doc.pk)
        return doc

    def test_pdf_defaults_apply_to_later_uploads_and_allow_one_file_override(self):
        normal = self.create('documents')
        self.assertFalse(normal.default_page_embed)
        self.assertFalse(KbTracker.objects.filter(kb=normal).exists())
        for purpose in ("documents", "records"):
            options = {"record_fields": "Reference"} if purpose == "records" else {}
            library = self.create(purpose, pdf_layout="visual", **options)
            self.assertFalse(library.default_page_embed)
            self.assertFalse(self.upload(library, "scan.pdf", b"PDF").page_embed)
            self.assertTrue(self.upload(library, "drawing.pdf", b"PDF", page_embed="on").page_embed)
            self.assertFalse(self.upload(library, "note.txt", b"note", page_embed="on").page_embed)

    def test_recurring_reports_fill_the_chosen_fields_on_the_parent_tracker(self):
        library = self.create('records', record_fields='Reference，Amount\nReference')
        self.assertEqual(library.tracker.fields, [{'label': 'Reference'}, {'label': 'Amount'}])
        self.assertTrue(library.tracker.enabled)
        with patch('kb.tracker._llm_invoke', side_effect=['{"Reference":"A","Amount":1}',
                                                          '{"Reference":"B","Amount":2}']):
            for reference in ('A', 'B'):
                doc = self.upload(library, reference + '.txt', reference.encode())
                Document.objects.filter(pk=doc.pk).update(md_content=reference, status=Document.Status.COMPLETED)
                self.assertTrue(tracker.run_extraction(doc.pk))
                self.assertFalse(tracker.run_extraction(doc.pk))
        self.assertEqual({row.values['Reference'] for row in library.tracker.rows.all()}, {'A', 'B'})

    def test_wide_tracker_keeps_all_fields_through_creation_edit_extraction_and_export(self):
        labels = [f'检查项{i:02d}' for i in range(1, 33)]
        library = self.create('records', record_fields='，'.join(labels))
        config = library.tracker
        self.assertEqual(config.fields, [{'label': label} for label in labels])

        url = reverse('kb:tracker', args=[library.slug])
        old_version = config.schema_version
        labels += ['复核人', '复核日期']
        response = self.client.post(url, {'action': 'config_save', 'fields_text': '\n'.join([*labels, labels[-1]])},
                                    HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(response.json()['ok'])
        config.refresh_from_db()
        self.assertEqual(config.fields, [{'label': label} for label in labels])
        self.assertEqual(config.schema_version, old_version + 1)

        values = {label: f'值{i}' for i, label in enumerate(labels)}
        body = json.dumps(values, ensure_ascii=False)
        doc = self.upload(library, 'inspection.txt', body.encode())
        Document.objects.filter(pk=doc.pk).update(md_content=body, status=Document.Status.COMPLETED)
        with patch('kb.tracker._llm_invoke', return_value=body) as invoke:
            self.assertTrue(tracker.run_extraction(doc.pk))
            invoke.assert_called_once()
            prompt = invoke.call_args.args[0]
            for label in labels:
                self.assertIn(f'- {label}\n', prompt)
        self.assertEqual(config.rows.get().values, values)
        self.assertEqual(self.client.get(url).context['displayed_fields'], labels)
        with BytesIO(self.client.get(url, {'xlsx': '1'}).content) as exported:
            book = load_workbook(exported, read_only=True)
            try:
                header, record = list(book.active.values)
                self.assertEqual([record[header.index(label)] for label in labels], list(values.values()))
            finally:
                book.close()

    def test_spreadsheets_import_rows_without_ocr_or_vectors_even_with_an_old_form(self):
        for options in ({}, {"sheet_mode": "search"}):
            with self.subTest(options=options):
                library = self.create("spreadsheets", **options)
                self.assertTrue(library.table_query)
                self.assertTrue(library.tracker.enabled)
                doc = self.upload(library, "maintenance.csv", b"Item,Hours\nPump,3\nMotor,5\n")
                with patch("kb.pipeline.run_indexing") as index, patch("kb.pipeline.run_ocr_with_images") as parse:
                    pipeline.process_document(str(doc.pk))
                doc.refresh_from_db()
                self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)
                index.assert_not_called()
                parse.assert_not_called()
                rows = list(library.tracker.rows.order_by("source_row"))
                self.assertEqual([r.source_row for r in rows], [2, 3])
                self.assertEqual([r.values["Item"] for r in rows], ["Pump", "Motor"])

    def test_visual_gallery_embeds_photos_and_album_pages_without_ocr_or_text_vectors(self):
        from contextlib import nullcontext
        from kb.models import ChunkProvenance

        library = self.create("gallery")
        data = BytesIO()
        Image.new("RGB", (32, 24), "blue").save(data, "PNG")
        photo = self.upload(library, "photo.png", data.getvalue())
        album = self.upload(library, "album.pdf", build_pdf([{}, {"image": [(10, 20, 50, 60)]}]))
        self.assertTrue(album.page_embed)
        store = MagicMock()
        store._collection.metadata = {}
        embeddings = MagicMock(spec=["embed_contents"])
        embeddings.embed_contents.side_effect = lambda batch: [[1., 2.] for _ in batch]
        with (patch("kb.pipeline._embeddings", return_value=embeddings),
              patch("kb.pipeline._chroma_writer", return_value=nullcontext(store)),
              patch("kb.pipeline._ocr_pdf") as ocr, patch("kb.index_batches.write_batches") as texts,
              patch("kb.tracker.run_extraction_async")):
            for doc, expected in ((photo, 1), (album, 2)):
                pipeline.process_document(str(doc.pk))
                doc.refresh_from_db()
                self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)
                self.assertEqual(doc.chunk_count, expected)
                inputs = embeddings.embed_contents.call_args.args[0]
                self.assertEqual(len(inputs), expected)
                self.assertTrue(all([part["type"] for part in parts] == ["image"] for parts in inputs))
            ocr.assert_not_called()
            texts.assert_not_called()
        self.assertCountEqual(ChunkProvenance.objects.filter(document=album).values_list("page_start", flat=True), [0, 1])
        self.assertContains(self.client.get(reverse("kb:document_html", args=[album.pk])),
                            reverse("kb:document_page", args=[album.pk, 1]))
        self.assertContains(self.client.get(reverse("kb:manage_detail", args=[library.slug])), photo.gallery_preview_url)
        image = self.client.get(photo.gallery_preview_url)
        self.assertEqual(image.headers["Content-Type"], "image/jpeg")
        # Consume through the test client so it releases the stream without closing the test transaction.
        self.assertTrue(b"".join(image.streaming_content).startswith(b"\xff\xd8"))
        self.client.force_login(get_user_model().objects.create_user("wizard-other"))
        self.assertEqual(self.client.get(photo.gallery_preview_url).status_code, 404)

    def test_turning_off_album_visual_search_queues_ocr_and_only_removes_this_documents_pages(self):
        from kb.models import ChunkProvenance
        library = self.create("gallery")
        album = self.upload(library, "album.pdf", build_pdf([{}]))
        Document.objects.filter(pk=album.pk).update(status=Document.Status.COMPLETED, chunk_count=1)
        other = Document.objects.create(kb=album.kb, original_name="other.pdf", page_embed=True)
        for doc in (album, other):
            ChunkProvenance.objects.create(document=doc, kb_slug=album.kb.slug, chunk_id=f"page-{doc.pk}-0")
        store = MagicMock()
        with (patch("kb.pipeline.chroma_client", return_value=store), patch("kb.pipeline.process_document_async") as queue,
              self.captureOnCommitCallbacks(execute=True)):
            response = self.client.post(reverse("kb:doc_page_embed", args=[library.slug, album.pk]), {"enable": "0"})
        self.assertTrue(response.json()["queued"])
        queue.assert_called_once_with(album.pk)
        store.get_collection.return_value.delete.assert_called_once_with(ids=[f"page-{album.pk}-0"])
        self.assertEqual(ChunkProvenance.objects.get().document_id, other.pk)
        album.refresh_from_db()
        self.assertFalse(album.page_embed)
        self.assertEqual(album.status, Document.Status.PENDING)
        with (patch("kb.pipeline._ocr_pdf", return_value=("Album text", {}, [])) as ocr,
              patch("kb.pipeline.run_indexing", return_value=1), patch("kb.tracker.run_extraction_async")):
            pipeline.process_document(str(album.pk))
        ocr.assert_called_once()
        album.refresh_from_db()
        self.assertEqual(album.status, Document.Status.COMPLETED)
        self.assertEqual(album.md_content, "Album text")

    def test_invalid_choices_leave_no_partially_configured_library(self):
        for data in ({'purpose': 'unknown'}, {'purpose': 'records', 'record_fields': ' , '},
                     {'purpose': 'records', 'record_fields': 'field<name>'}):
            with self.subTest(data=data):
                response = self.client.post(reverse('kb:manage_list'), {
                    'action': 'create_kb', 'name': 'invalid', 'access_level': 'individual', **data,
                }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
                self.assertEqual(response.status_code, 400)
                self.assertFalse(KnowledgeBase.objects.exists())
