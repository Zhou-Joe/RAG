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
        library = self.create('documents', pdf_layout='visual')
        for filename in ('one.pdf', 'two.pdf'):
            self.assertTrue(self.upload(library, filename, b'PDF').page_embed)
        self.assertFalse(self.upload(library, 'three.pdf', b'PDF', page_embed='off').page_embed)
        self.assertFalse(self.upload(library, 'note.txt', b'note').page_embed)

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

    def test_spreadsheet_modes_dispatch_to_text_embeddings_or_source_rows(self):
        data = b'Item,Summary\nA,Recurring maintenance\nB,New control\n'
        for mode in ('search', 'rows'):
            with self.subTest(mode=mode):
                library = self.create('spreadsheets', sheet_mode=mode)
                doc = self.upload(library, 'maintenance.csv', data)
                self.assertEqual(doc.kb.table_query, mode == 'rows')
                with patch('kb.pipeline.run_indexing', return_value=1) as index, patch(
                    'kb.tracker.run_extraction_async'
                ):
                    pipeline.process_document(str(doc.pk))
                doc.refresh_from_db()
                self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)
                if mode == 'search':
                    self.assertIn('Recurring maintenance', index.call_args.args[0])
                    self.assertFalse(KbTracker.objects.filter(kb=library).exists())
                else:
                    index.assert_not_called()
                    self.assertEqual(set(library.tracker.rows.values_list('source_row', flat=True)), {2, 3})

    def test_gallery_previews_follow_document_access_and_include_blank_album_pages(self):
        library = self.create('gallery')
        data = BytesIO()
        Image.new('RGB', (32, 24), 'blue').save(data, 'PNG')
        doc = self.upload(library, 'photo.png', data.getvalue())
        with patch('kb.pipeline.run_indexing', return_value=2), patch('kb.tracker.run_extraction_async'):
            pipeline.process_document(str(doc.pk))
        doc.refresh_from_db()
        preview = doc.gallery_preview_url
        self.assertTrue(preview)
        self.assertContains(self.client.get(reverse('kb:manage_detail', args=[library.slug])), preview)
        status = self.client.get(reverse('kb:doc_status', args=[library.slug])).json()
        self.assertEqual(status['docs'][0]['preview_url'], preview)
        self.assertEqual(self.client.get(preview).headers['Content-Type'], 'image/jpeg')
        album = self.upload(library, 'album.pdf', build_pdf([{}, {'image': [(10, 20, 50, 60)]}]))
        self.assertTrue(album.page_embed)
        embeddings = MagicMock(spec=['embed_contents'])
        embeddings.embed_contents.return_value = [[1., 2.], [2., 1.]]
        store = MagicMock()
        with patch('kb.pipeline._embeddings', return_value=embeddings):
            self.assertEqual(pipeline._index_all_document_pages(store, album, album.kb.slug, []), 2)
        self.assertEqual([m['page'] for m in store._collection.upsert.call_args.kwargs['metadatas']], [0, 1])
        self.client.force_login(get_user_model().objects.create_user('wizard-other'))
        self.assertEqual(self.client.get(preview).status_code, 404)

    def test_invalid_choices_leave_no_partially_configured_library(self):
        for data in ({'purpose': 'unknown'}, {'purpose': 'records', 'record_fields': ' , '},
                     {'purpose': 'spreadsheets', 'sheet_mode': 'unknown'},
                     {'purpose': 'documents', 'pdf_layout': 'unknown'}):
            with self.subTest(data=data):
                response = self.client.post(reverse('kb:manage_list'), {
                    'action': 'create_kb', 'name': 'invalid', 'access_level': 'individual', **data,
                }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
                self.assertEqual(response.status_code, 400)
                self.assertFalse(KnowledgeBase.objects.exists())
