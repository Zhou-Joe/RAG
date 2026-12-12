"""PowerPoint upload, safe offline extraction, slide indexing and retrieval."""
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from kb import keyword_index, pipeline
from kb.document_formats import PPT_MAX_BYTES, PPT_SIZE_ERROR, office_email_to_markdown
from kb.md2html import md_to_html
from kb.models import Document, KnowledgeBase
from kb.pptx_reader import read_pptx
from kb.structured_data import lookup_related
from kb.tests.presentation_samples import pptx_bytes
from kb.tests.test_ppt_binary import ppt_payload


def modified(raw, **overrides):
    out = BytesIO()
    with ZipFile(BytesIO(raw)) as src, ZipFile(out, 'w') as dst:
        for part in src.namelist():
            data = src.read(part)
            if part in overrides:
                change = overrides.pop(part)
                data = change(data) if callable(change) else change
            dst.writestr(part, data)
        for name, data in overrides.items():
            dst.writestr(name, data)
    return out.getvalue()


class PresentationReaderTests(SimpleTestCase):
    def test_100_mib_is_inclusive_for_presentations_only(self):
        self.assertEqual(PPT_MAX_BYTES, 100 * 1024 * 1024)
        directory = Path(self.enterContext(TemporaryDirectory()))
        for ext, reader in (('ppt', 'kb.ppt_binary.read_ppt'), ('pptx', 'kb.pptx_reader.read_pptx')):
            with self.subTest(ext=ext), patch(reader, return_value=('Slides', {})) as extract:
                source = directory / ('deck.' + ext)
                with source.open('wb') as handle:
                    handle.truncate(PPT_MAX_BYTES)
                self.assertEqual(office_email_to_markdown(source, ext), ('Slides', {}))
                self.assertEqual(extract.call_args.args[0], source)
                with self.assertRaisesMessage(ValueError, '25 MB'):
                    office_email_to_markdown(source, 'docx')
                with source.open('ab') as handle:
                    handle.write(b'x')
                with self.assertRaisesMessage(ValueError, PPT_SIZE_ERROR):
                    office_email_to_markdown(source, ext)
                extract.assert_called_once()

    def test_text_only_reads_skip_media_without_losing_the_image_notice(self):
        original = ZipFile.read
        def read(archive, name, *args, **kwargs):
            self.assertFalse(name.startswith('ppt/media/'))
            return original(archive, name, *args, **kwargs)

        with patch.object(ZipFile, 'read', read):
            text, images = read_pptx(pptx_bytes('Arrival times', png=b'placeholder'), include_images=False)
        self.assertTrue(images)
        self.assertEqual(text, '## Slide 1\n\nArrival times')

    def test_slide_order_is_the_visible_deck_order_and_numbering_survives_blanks(self):
        raw = pptx_bytes('Last', '', 'First')
        package = modified(raw, **{
            'ppt/_rels/presentation.xml.rels': lambda data: data.replace(b'slides/slide1.xml', b'/ppt/slides/slide3.xml')
                .replace(b'Target="slides/slide3.xml"', b'Target="slides/slide1.xml"'),
            'ppt/notesSlides/notesSlide1.xml': '<notes>Confidential</notes>',
            'ppt/slides/slide4.xml': '<sld>Deleted</sld>',
        })
        self.assertEqual(read_pptx(package), ('## Slide 1\n\nFirst\n\n## Slide 3\n\nLast', {}))

    def test_grouped_runs_table_chart_diagram_and_only_local_image(self):
        image = BytesIO()
        Image.new('RGB', (15, 20)).save(image, 'PNG')
        extra = b'''<p:grpSp xmlns:r="http://purl.oclc.org/ooxml/officeDocument/relationships">
          <p:sp><p:txBody><a:p><a:r><a:t>Zone</a:t></a:r><a:r><a:t>101</a:t></a:r>
            <a:br/><a:fld><a:t>2026</a:t></a:fld></a:p></p:txBody></p:sp>
          <a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>A &amp; B</a:t></a:r></a:p></a:txBody></a:tc>
            <a:tc><a:txBody><a:p><a:r><a:t>27</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl>
          <a:blip r:embed="local"/><a:blip r:embed="remote"/>
          <a:chart r:id="graph"/><a:relIds r:dm="diagram"/>
        </p:grpSp>'''
        package = modified(pptx_bytes('![remote](https://example.com/img)'), **{
            'ppt/slides/slide1.xml': lambda data: data.replace(b'</p:spTree>', extra + b'</p:spTree>'),
            'ppt/slides/_rels/slide1.xml.rels': '''<Relationships>
              <Relationship Id="local" Target="../media/img.PNG"/>
              <Relationship Id="remote" TargetMode="External" Target="https://example.com/remote.png"/>
              <Relationship Id="graph" Target="../charts/chart1.xml"/>
              <Relationship Id="diagram" Target="../diagrams/data1.xml"/>
            </Relationships>''',
            'ppt/media/img.PNG': image.getvalue(),
            'ppt/charts/chart1.xml': '''<chartSpace><chart><ser><tx><v>Seats</v></tx>
              <cat><strCache><pt idx="0"><v>Carousel</v></pt></strCache></cat>
              <val><numCache><pt idx="0"><v>88</v></pt></numCache></val></ser></chart></chartSpace>''',
            'ppt/diagrams/data1.xml': '<data><p><r><t>Operations</t></r></p></data>',
        })
        md, images = read_pptx(package)
        self.assertIn('Zone101\n2026', md)
        self.assertIn('Seats', md)
        self.assertIn('Carousel 88', md)
        self.assertIn('Operations', md)
        self.assertEqual(md.count('A &amp; B'), 1)
        html = md_to_html(md)
        self.assertIn('<td>A &amp; B</td><td>27</td>', html)
        self.assertEqual(html.count('<img'), 1)
        self.assertEqual(len(images), 1)
        self.assertRegex(next(iter(images)), r'^[0-9a-f]{64}\.png$')
        self.assertIn('images/' + next(iter(images)), html)

    def test_malformed_missing_encrypted_and_oversized_input(self):
        good = pptx_bytes('First', 'Second')
        for payload in (b'not a zip', modified(good, **{'ppt/slides/slide2.xml': b'<invalid/>'}),
                        modified(good, **{'ppt/presentation.xml': '<!DOCTYPE root><root/>'})):
            with self.assertRaisesMessage(ValueError, 'PPTX'):
                read_pptx(payload)
        with self.assertRaisesMessage(ValueError, '加密'):
            read_pptx(bytes.fromhex('d0cf11e0a1b11ae1') + 'EncryptedPackage'.encode('utf-16le'))
        with self.assertRaisesMessage(ValueError, '没有可读取'):
            read_pptx(pptx_bytes(''))
        with patch('kb.pptx_reader.MAX_EXPANDED_BYTES', 100), self.assertRaisesMessage(ValueError, '解压内容过大'):
            read_pptx(good)
        with patch('kb.pptx_reader.MAX_TEXT_CHARS', 9), self.assertRaisesMessage(ValueError, '内容过多'):
            read_pptx(good)


class PresentationUploadTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=root / 'media', DATA_DIR=root / 'data'))
        self.owner = get_user_model().objects.create_user('presentation-owner')
        self.folder = KnowledgeBase.objects.create(name='Presentations', slug='presentations', is_folder=True,
                                                  created_by=self.owner, visibility='individual')
        self.client.force_login(self.owner)
        self.url = reverse('kb:manage_detail', args=[self.folder.slug])

    def upload(self, name, raw):
        with patch('kb.pipeline.process_document_async') as process:
            response = self.client.post(self.url, {'file': SimpleUploadedFile(name, raw), 'page_embed': 'on'},
                                        HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        if response.json()['ok']:
            process.assert_called_once()
        else:
            process.assert_not_called()
        return response

    def test_upload_extract_index_and_search_by_slide(self):
        for name, raw, query in [('deck.2026.PPTX', pptx_bytes('First', 'Monorail schedule'), 'Monorail'),
                                 ('legacy.ppt', ppt_payload(), '结束')]:
            with self.subTest(name=name):
                response = self.upload(name, raw)
                self.assertEqual(response.status_code, 200, response.content)
                doc = Document.objects.get(pk=response.json()['doc_id'])
                self.assertEqual(doc.kb.parent_id, self.folder.pk)
                self.assertEqual(doc.badge_label, 'PPT')
                self.assertFalse(doc.page_embed)
                store = MagicMock()
                store._embedding_function.chunk_size = 8
                store._collection.metadata = {}
                store.get.return_value = {'ids': []}
                with (patch('kb.pipeline._chroma_writer', return_value=nullcontext(store)),
                      patch('kb.pipeline._ocr_pdf') as ocr, patch('kb.tracker.run_extraction_async') as extract):
                    pipeline.process_document(str(doc.pk))
                doc.refresh_from_db()
                self.assertEqual(doc.status, Document.Status.COMPLETED, doc.error_msg)
                self.assertIn(query, doc.html_content)
                ocr.assert_not_called()
                extract.assert_called_once_with(doc.pk)
                chunks = store.add_documents.call_args.args[0]
                self.assertEqual([c.metadata['section'] for c in chunks], ['Slide 1', 'Slide 2'])
                self.assertEqual(keyword_index.search(doc.kb.slug, query)[0]['section'], 'Slide 2')
                hits = lookup_related(query, user=self.owner)['manual_matches']
                self.assertEqual((hits[0]['doc_id'], hits[0]['section']), (str(doc.pk), 'Slide 2'))
                peer = get_user_model().objects.create_user('reader-' + doc.file_type)
                self.assertFalse(lookup_related(query, user=peer)['manual_matches'])

    def test_embedded_pictures_are_served_only_under_library_permissions(self):
        data = BytesIO()
        Image.new('RGB', (32, 32)).save(data, 'PNG')
        response = self.upload('diagram.pptx', pptx_bytes('Diagram', png=data.getvalue()))
        doc = Document.objects.get(pk=response.json()['doc_id'])
        with patch('kb.pipeline.run_indexing', return_value=1), patch('kb.tracker.run_extraction_async'):
            pipeline.process_document(str(doc.pk))
        doc.refresh_from_db()
        filename = next(pipeline.doc_image_dir(doc.pk).iterdir()).name
        image_url = reverse('kb:doc_image', args=[doc.pk, filename])
        self.assertIn(image_url, doc.html_content)
        image = self.client.get(image_url)
        self.assertEqual(b''.join(image.streaming_content), data.getvalue())
        self.client.force_login(get_user_model().objects.create_user('unrelated-reader'))
        self.assertEqual(self.client.get(image_url).status_code, 404)

    def test_size_limit_rejects_presentation_before_creating_a_document_or_child(self):
        with patch('kb.document_formats.PPT_MAX_BYTES', 2):
            response = self.upload('large.pptx', b'large')
        self.assertFalse(response.json()['ok'])
        self.assertEqual(response.json()['message'], PPT_SIZE_ERROR)
        self.assertFalse(Document.objects.exists())
        self.assertFalse(KnowledgeBase.objects.filter(parent=self.folder).exists())
