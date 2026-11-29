"""Application upload → configured OCR → real Chroma/keyword/citation storage."""
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pypdfium2 as pdfium
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from langchain_core.embeddings import Embeddings

from kb.models import ChunkProvenance, Document, KnowledgeBase, SiteConfig
from kb.tests.test_ocr_client import regions


class LocalTestEmbeddings(Embeddings):
    """Only vector generation is a fixture; storage and citations stay real."""
    chunk_size = 4

    def embed_documents(self, texts):
        return [[1.0, float(len(text) % 11) / 11, 0.5, 0.25] for text in texts]

    def embed_query(self, text):
        return self.embed_documents([text])[0]


class OvisIngestionTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        settings = override_settings(MEDIA_ROOT=self.root / 'media', DATA_DIR=self.root / 'data',
                                    CHROMA_ROOT=self.root / 'chroma')
        settings.enable()
        self.addCleanup(settings.disable)
        from kb import keyword_index
        # Each case uses its own keyword database.
        patcher = patch.object(keyword_index, '_SCHEMA_READY', False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.user = get_user_model().objects.create_user('ovis-uploader', is_staff=True)
        self.client.force_login(self.user)
        self.folder = KnowledgeBase.objects.create(name='OCR application test', slug='ovis-upload-test',
                                                   is_folder=True, created_by=self.user)
        config = SiteConfig.get()
        config.ocr_api_base = 'http://ocr.test/v1'
        config.ocr_model = 'company-ovis'
        config.ocr_api_key = 'test-key'
        config.embedding_base_url = 'http://localhost:9999/v1'
        config.embedding_model = 'fixture-embedding'
        config.embedding_dimensions = 4
        config.save()
        pdf = pdfium.PdfDocument.new()
        page = pdf.new_page(200, 300)
        page.close()
        buffer = io.BytesIO()
        pdf.save(buffer)
        pdf.close()
        with patch('kb.pipeline.process_document_async'):
            response = self.client.post(reverse('kb:manage_detail', args=[self.folder.slug]),
                                        {'file': SimpleUploadedFile('manual.pdf', buffer.getvalue())},
                                        HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200, response.content)
        self.doc = Document.objects.get(pk=response.json()['doc_id'])

    def process(self, handler):
        from kb.pipeline import process_document
        with patch('kb.ocr_client._TRANSPORT', httpx.MockTransport(handler)), \
                patch('kb.pipeline._embeddings', return_value=LocalTestEmbeddings()), \
                patch('kb.tracker.run_extraction_async'):
            process_document(str(self.doc.id))
        self.doc.refresh_from_db()

    def test_upload_index_view_and_evidence_preserve_ocr_regions(self):
        def handler(request):
            self.assertEqual(request.url.path, '/v1/chat/completions')
            self.assertEqual(request.headers['authorization'], 'Bearer test-key')
            self.assertEqual(json.loads(request.content)['model'], 'company-ovis')
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                  'message': {'content': json.dumps(regions(), ensure_ascii=False)}}]})
        self.process(handler)
        self.assertEqual(self.doc.status, Document.Status.COMPLETED, self.doc.error_msg)
        self.assertGreater(self.doc.chunk_count, 0)
        self.assertIn('<table>', self.doc.html_content)
        self.assertIn('25 Nm', self.doc.html_content)
        self.assertIn('更换后重新检查', self.doc.md_content)
        self.assertTrue(ChunkProvenance.objects.filter(document=self.doc).exists())
        from kb.provenance import load_content_list
        self.assertEqual(load_content_list(self.doc.id)[2]['bbox'], [100, 500, 800, 800])
        from kb.pipeline import chroma_client, _chroma_collection_name
        client = chroma_client(self.doc.kb.slug)
        try:
            self.assertGreater(client.get_collection(_chroma_collection_name(self.doc.kb.slug)).count(), 0)
        finally:
            client.close()
        import sqlite3
        with sqlite3.connect(self.root / 'data' / 'keyword.db') as conn:
            self.assertGreater(conn.execute('SELECT count(*) FROM chunk').fetchone()[0], 0)
        image = next((self.root / 'data' / 'doc_images').rglob('*.jpg'))
        response = self.client.get(reverse('kb:doc_image', args=[self.doc.id, image.name]))
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_service_failure_marks_document_failed_and_retry_uses_new_settings(self):
        self.process(lambda request: httpx.Response(401, json={'error': 'bad key'}))
        self.assertEqual(self.doc.status, Document.Status.FAILED)
        self.assertIn('HTTP 401', self.doc.error_msg)
        self.assertFalse(ChunkProvenance.objects.filter(document=self.doc).exists())
        config = SiteConfig.get()
        config.ocr_api_base = 'http://new-ocr.test/v1'
        config.ocr_api_key = 'replacement-key'
        config.save()
        def handler(request):
            self.assertEqual(request.url.host, 'new-ocr.test')
            self.assertEqual(request.headers['authorization'], 'Bearer replacement-key')
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                                  'message': {'content': json.dumps(regions(), ensure_ascii=False)}}]})
        self.process(handler)
        self.assertEqual(self.doc.status, Document.Status.COMPLETED, self.doc.error_msg)
        self.assertEqual(self.doc.error_msg, '')

    def test_native_markdown_batch_indexes_text_with_original_page_evidence(self):
        config = SiteConfig.get()
        config.ocr_api_base = 'http://ocr.test'
        config.save()
        def handler(request):
            if request.url.path == '/tasks':
                return httpx.Response(200, json={'tasks': ['document_markdown']})
            self.assertEqual(request.url.path, '/ocr_batch')
            self.assertEqual(len(json.loads(request.content)['pages']), 1)
            return httpx.Response(200, json={'texts': [
                '# Pump manual\n\nInspect the pressure gauge daily.\n\n'
                '<table>\n<tr><td>Pressure range</td><td>10 bar</td></tr>\n</table>']})
        self.process(handler)
        self.assertEqual(self.doc.status, Document.Status.COMPLETED, self.doc.error_msg)
        self.assertIn('<td>10 bar</td>', self.doc.html_content)
        chunk = ChunkProvenance.objects.filter(document=self.doc).first()
        self.assertIsNotNone(chunk)
        preview = self.client.get(reverse('kb:evidence_preview', args=[chunk.chunk_id])).json()
        self.assertEqual(preview['source_pages'], [0])
        self.assertEqual(preview['location_precision'], 'page')
        self.assertTrue(preview['has_pdf'])
        self.assertTrue(all(b['bbox'] is None for b in preview['blocks']))
        page = self.client.get(reverse('kb:evidence_page', args=[chunk.chunk_id]))
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page['Content-Type'], 'image/png')
