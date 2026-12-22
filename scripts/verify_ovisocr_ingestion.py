"""Verify real OCR through application upload, indexing, document and evidence APIs.

Run with the application Python. All application data is temporary. Embeddings
are a deterministic fixture; OCR, Chroma, keyword storage and HTTP views are real.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pdf', type=Path, required=True)
    parser.add_argument('--api-base', default='http://127.0.0.1:8889/v1')
    parser.add_argument('--model', default='ATH-MaaS/OvisOCR3')
    args = parser.parse_args()
    if not args.pdf.is_file():
        parser.error('PDF file does not exist')
    (ROOT / '.runtime').mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='ovis-app-check-', dir=ROOT / '.runtime') as folder:
        os.environ['FOS_DATA_DIR'] = folder
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'fos_rag.settings')
        import django
        django.setup()
        from django.core.management import call_command
        from django.contrib.auth import get_user_model
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import Client
        from django.urls import reverse
        from langchain_core.embeddings import Embeddings
        from kb.models import ChunkProvenance, Document, KnowledgeBase
        from kb.ocr_models import is_paddle, provider_name

        class TestEmbeddings(Embeddings):
            def embed_documents(self, texts):
                return [[1., .5, float(len(text) % 7) / 7, .25] for text in texts]
            def embed_query(self, text):
                return self.embed_documents([text])[0]

        call_command('migrate', verbosity=0, interactive=False)
        user = get_user_model().objects.create_user('isolated-ocr-check', is_staff=True)
        client = Client()
        client.force_login(user)
        result = client.post(reverse('kb:settings'), {
            'action': 'preset_save', 'category': 'ocr', 'preset_name': 'Live OCR verification',
            'ocr_api_base': args.api_base, 'ocr_model': args.model,
            'ocr_api_key': os.environ.get('PADDLEOCR_API_KEY' if is_paddle(args.model) else 'OVISOCR_API_KEY', ''),
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert result.status_code == 200 and result.json()['ok'], result.content
        readiness = client.post(reverse('kb:settings_test'), {'target': 'ocr'}).json()['results']['ocr']
        assert readiness['ok'], readiness
        library = KnowledgeBase.objects.create(name='Isolated live OCR verification', slug='live-ocr-verification',
                                                is_folder=True, created_by=user)
        with patch('kb.pipeline.process_document_async'):
            uploaded = client.post(reverse('kb:manage_detail', args=[library.slug]), {
                'file': SimpleUploadedFile(args.pdf.name, args.pdf.read_bytes()),
            }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        assert uploaded.status_code == 200 and uploaded.json()['ok'], uploaded.content
        document = Document.objects.get(pk=uploaded.json()['doc_id'])
        from kb.ingestion import run_next
        with patch('kb.pipeline._embeddings', return_value=TestEmbeddings()), \
                patch('kb.tracker.run_extraction_async'):
            assert run_next()
        document.refresh_from_db()
        assert document.status == Document.Status.COMPLETED, document.error_msg
        assert document.chunk_count > 0 and document.md_content.strip()
        citation = ChunkProvenance.objects.filter(document=document).first()
        assert citation is not None, 'Missing stored citation'
        page = client.get(reverse('kb:document_page', args=[document.pk, 0]))
        assert page.status_code == 200 and page['Content-Type'].startswith('image/')
        page.close()
        html = client.get(reverse('kb:document_html', args=[document.pk]))
        assert html.status_code == 200 and b'data-page' in html.content
        preview = client.get(reverse('kb:evidence_preview', args=[citation.chunk_id]))
        assert preview.status_code == 200, preview.content
        evidence = client.get(reverse('kb:evidence_page', args=[citation.chunk_id]))
        assert evidence.status_code == 200, evidence.content[:200]
        evidence.close()
        from kb.pipeline import chroma_client, _chroma_collection_name
        vectors = chroma_client(document.kb.slug)
        try:
            vector_count = vectors.get_collection(_chroma_collection_name(document.kb.slug)).count()
        finally:
            vectors.close()
        assert vector_count > 0
        from kb.keyword_index import search
        keyword_results = search(document.kb.slug, ' '.join(document.md_content.split()[:15]))
        assert keyword_results, 'Missing keyword index'
        report = {'passed': True, 'ocr': f'real configured {provider_name(args.model)} API',
                  'embeddings': 'deterministic test fixture, isolated data only',
                  'checks': ['settings save', 'connection test', 'PDF upload', 'queue processing',
                             'real OCR', 'Chroma', 'keyword index', 'HTML page anchors',
                             'original PDF page', 'citation preview', 'evidence page image'],
                  'chunk_count': document.chunk_count, 'vector_count': vector_count,
                  'citation_blocks': citation.blocks, 'markdown': document.md_content}
        out = ROOT / 'output/ovisocr_smoke/application_result.json'
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
        print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()
