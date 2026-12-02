from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from langchain_core.embeddings import Embeddings

from kb import keyword_index
from kb.models import Document, KnowledgeBase, TrackerRow
from kb.pipeline import _chroma_collection_name, _publish_document, chroma_client, process_document
from kb.spreadsheet_rows import row_documents_q


class FixtureEmbeddings(Embeddings):
    def embed_documents(self, texts):
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text):
        return [1.0, 0.0]


class SpreadsheetModeTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=self.root / 'media', DATA_DIR=self.root / 'data',
                                            CHROMA_ROOT=self.root / 'chroma', MD_ROOT=self.root / 'md'))
        self.enterContext(patch.object(keyword_index, '_SCHEMA_READY', False))
        self.worker = self.enterContext(patch('kb.pipeline.process_document_async'))
        self.enterContext(patch('kb.pipeline._embeddings', return_value=FixtureEmbeddings()))
        self.enterContext(patch('kb.tracker.run_extraction_async'))
        self.owner = get_user_model().objects.create_user('workbook-owner')
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name='Park', slug='park-sheets', is_folder=True,
                                               created_by=self.owner, visibility='individual')

    def upload(self, name, mode=''):
        response = self.client.post(reverse('kb:manage_detail', args=[self.kb.slug]), {
            'file': SimpleUploadedFile(name, b'Attraction,Opens\nCastle,08:30\n'), 'spreadsheet_mode': mode,
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200, response.content)
        return Document.objects.get(pk=response.json()['doc_id'])

    def mode(self, document, value):
        url = reverse('kb:doc_spreadsheet_mode', args=[self.kb.slug, document.pk])
        return self.client.post(url, {'spreadsheet_mode': value})

    def default(self, value):
        return self.client.post(reverse('kb:kb_rename', args=[self.kb.slug]),
                                {'name': self.kb.name, 'spreadsheet_default': value}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def process(self, doc):
        process_document(str(doc.pk))
        doc.refresh_from_db()
        self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)

    def vector_count(self, doc):
        with closing(chroma_client(doc.kb.slug)) as client:
            return client.get_collection(_chroma_collection_name(doc.kb.slug), embedding_function=None).count()

    def test_round_trip_and_global_reprocessing_preserve_explicit_siblings(self):
        follow = self.upload('follow.csv')
        pinned = self.upload('pinned.csv', 'vector')
        for doc in (follow, pinned):
            self.process(doc)
            self.assertGreater(self.vector_count(doc), 0)
        self.assertEqual(self.default('rows').status_code, 200)
        follow.refresh_from_db()
        pinned.refresh_from_db()
        self.assertEqual((follow.status, pinned.status), ('pending', 'completed'))
        self.process(follow)
        self.assertEqual(self.vector_count(follow), 0)
        self.assertEqual(keyword_index.get_chunks(follow.kb.slug, follow.original_name), [])
        self.assertEqual(follow.tracker_rows.get().values['Attraction'], 'Castle')
        self.assertSetEqual(set(Document.objects.filter(row_documents_q())), {follow})
        self.assertEqual(self.mode(follow, 'vector').json()['queued'], 1)
        self.process(follow)
        self.assertGreater(self.vector_count(follow), 0)
        self.assertIn('Castle', follow.md_content)
        self.assertFalse(TrackerRow.objects.filter(document=follow, source_row__isnull=False).exists())
        self.assertEqual(self.mode(follow, '').json()['queued'], 1)
        self.process(follow)
        self.assertEqual(self.vector_count(follow), 0)
        self.assertEqual(self.default('vector').status_code, 200)
        self.process(follow)
        self.assertGreater(self.vector_count(follow), 0)
        self.assertGreater(self.vector_count(pinned), 0)
        self.assertTrue(Path(follow.file.path).read_bytes().startswith(b'Attraction,Opens'))

    def test_pin_inherited_value_invalid_mode_read_only_and_interrupted_worker(self):
        doc = self.upload('race.csv')
        self.assertEqual(self.mode(doc, 'vector').json()['queued'], 0)
        self.assertEqual(self.default('rows').status_code, 200)
        self.assertEqual(self.mode(doc, 'bogus').status_code, 400)
        self.assertEqual(self.mode(doc, '').json()['queued'], 1)
        from kb.pipeline import SpreadsheetModeChanged, _document_failed
        with self.assertRaises(SpreadsheetModeChanged):
            _publish_document(doc, 'status')
        _document_failed(doc.pk, ValueError('stale worker'), doc.spreadsheet_revision)
        doc.refresh_from_db()
        self.assertEqual((doc.status, doc.error_msg, doc.spreadsheet_revision), ('pending', '', 1))
        self.process(doc)
        self.client.force_login(get_user_model().objects.create_user('another-workbook-reader'))
        self.assertEqual(self.mode(doc, 'vector').status_code, 404)
        self.assertEqual(self.default('vector').status_code, 404)

    def test_table_template_accepts_vector_xlsx_and_agent_routes_both_modes(self):
        from langchain.agents import create_agent
        from openpyxl import Workbook
        from kb.agent import _build_agent
        self.kb.table_query, self.kb.purpose = True, 'spreadsheets'
        self.kb.save()
        tracked = self.upload('hours.csv')
        self.process(tracked)
        sheets = Workbook()
        sheets.active.append(['Ride', 'Description'])
        sheets.active.append(['Castle', 'The gate opens at dawn.'])
        stream = BytesIO()
        sheets.save(stream)
        response = self.client.post(reverse('kb:manage_detail', args=[self.kb.slug]), {
            'file': SimpleUploadedFile('guide.xlsx', stream.getvalue()), 'spreadsheet_mode': 'vector',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        guide = Document.objects.get(pk=response.json()['doc_id'])
        self.process(guide)
        self.assertIn('gate opens at dawn', guide.md_content)
        self.assertFalse(guide.tracker_rows.exists())
        with patch('langchain.agents.create_agent', spec=create_agent) as factory, patch('kb.agent._get_llm'):
            _build_agent(self.kb.slug, 'mixed-mode', {}, 5, None, relationship_user_id=self.owner.pk)
        tools = {fn.__name__: fn for fn in factory.call_args.kwargs['tools'] if hasattr(fn, '__name__')}
        import json
        self.assertEqual(json.loads(tools['kb_search']('hours', kb_slug=tracked.kb.slug))['query_mode'], 'table')
        with patch('kb.retriever.search_folder', return_value=[]) as search:
            tools['kb_search']('gate', kb_slug=self.kb.slug)
        self.assertEqual(search.call_args.args[0], [guide.kb.slug])
