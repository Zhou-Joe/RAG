"""Exercise creation, extraction, evidence, permissions, review and retrieval."""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from kb import drawing_catalog as catalog, drawing_reader as reader, pipeline
from kb.models import Document, DrawingSheet, KnowledgeBase
from kb.rag_selection import RagSelection
from kb.tests.pdf_samples import build_pdf


class DrawingTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=root, DATA_DIR=Path(root)))
        self.user = get_user_model().objects.create_user('drawings')
        self.client.force_login(self.user)
        resp = self.client.post(reverse('kb:manage_list'), {
            'action': 'create_kb', 'name': 'Designs', 'access_level': 'individual', 'purpose': 'drawings',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.kb = KnowledgeBase.objects.get(slug=resp.json()['slug'])
        self.list_url = reverse('kb:drawings', args=[self.kb.slug])
        self.manage = reverse('kb:manage_detail', args=[self.kb.slug])

    def upload(self, name='drawing.pdf', raw=None):
        raw = raw or build_pdf([{'text': [(12, 24, 'V-1234', 12)]}])
        with patch('kb.pipeline.process_document_async'):
            resp = self.client.post(self.manage, {'file': SimpleUploadedFile(name, raw)},
                                    HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertTrue(resp.json()['ok'], resp.content)
        return Document.objects.get(pk=resp.json()['doc_id'])

    def sheet(self, drawing='A-42', rev='A', **kw):
        doc = self.upload()
        data = reader.normalise(dict(kind='assembly', title=dict(drawing=drawing, revision=rev), **kw))
        s = DrawingSheet.objects.create(document=doc, page=1, data=data)
        doc.md_content, _ = reader.document_text([s])
        doc.status = 'completed'
        doc.save()
        return s

    def url(self, action, sheet):
        return reverse('kb:drawing_'+action, args=[self.kb.slug, sheet.pk])

    def test_creation_and_upload_contract(self):
        self.assertTrue(self.kb.default_page_embed)
        self.assertFalse(self.kb.table_query)
        self.assertContains(self.client.get(self.manage), self.list_url)
        self.assertContains(self.client.get(reverse('kb:manage_list')), 'value="drawings"')
        self.assertTrue(self.upload().page_embed)
        resp = self.client.post(self.manage, {'file': SimpleUploadedFile('other.txt', b'test')},
                                HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertFalse(resp.json()['ok'])
        self.assertEqual(self.client.get(self.list_url).status_code, 200)

    def test_pdf_checkpoint_and_provenance(self):
        doc = self.upload(raw=build_pdf([{'text': [(12, 24, 'V-1234', 12)]}, {'rotate': 90}]))
        values = {'kind': 'part', 'title': {'drawing': 'V-1234', 'title': 'Pad'}, 'specs': {'material': 'UHMW'}}
        with patch('kb.ocr_client.page_regions', return_value=[]), patch('kb.config.llm_settings',return_value={'vision':True}), \
             patch('kb.drawing_reader.read_sheet',side_effect=[values,ValueError('failed')]):
            with self.assertRaises(ValueError):
                reader.drawing_document(doc, lambda *args: None)
        self.assertEqual(doc.drawing_sheets.count(),1)
        with patch('kb.drawing_reader.recognise',return_value=reader.normalise(values)) as read, \
             patch('kb.pipeline.run_indexing',return_value=5) as index, patch('kb.tracker.run_extraction_async'):
            pipeline.process_document(doc.pk)
        doc.refresh_from_db()
        self.assertEqual(doc.status, 'completed', doc.error_msg)
        read.assert_called_once()
        self.assertEqual(doc.drawing_sheets.count(),2)
        self.assertIn('UHMW',doc.md_content)
        self.assertEqual({b['page_idx'] for b in index.call_args.kwargs['content_list']},{0,1})
        self.assertIn('title.drawing', doc.drawing_sheets.get(page=1).data['positions'])

    def test_image_and_multiple_pictures_on_one_slide(self):
        buf = BytesIO()
        Image.new('RGB',(200,100),'white').save(buf,'PNG')
        doc = self.upload('single.png',buf.getvalue())
        data = reader.normalise({'kind':'part','title':{'drawing':'P-1'}})
        with patch('kb.drawing_reader.recognise',return_value=data):
            md,_,_=reader.drawing_document(doc,lambda *a: None)
        sheet=doc.drawing_sheets.get()
        self.assertIn(sheet.image,md)
        doc.status='completed'
        doc.save()
        self.assertEqual(self.client.get(self.url('source',sheet)).status_code,200)
        doc=self.upload('deck.pptx',b'example')
        names=['a'*64+'.png','b'*64+'.png']
        slide='## Slide 7\n\n'+'\n\n'.join(f'![](images/{n})' for n in names)
        import base64
        images={n:base64.b64encode(buf.getvalue()).decode() for n in names}
        with patch('kb.pipeline.run_ocr_with_images',return_value=(slide,images,None)), \
             patch('kb.drawing_reader.recognise',return_value=data):
            reader.drawing_document(doc,lambda *a: None)
        self.assertEqual(list(doc.drawing_sheets.values_list('page',flat=True)),[7,7])

    def test_access_status_and_cascade(self):
        sheet=self.sheet()
        urls=[self.list_url,self.url('detail',sheet),self.url('source',sheet)]
        for url in urls:
            self.assertEqual(self.client.get(url).status_code,200)
        self.client.force_login(get_user_model().objects.create_user('other', is_staff=True))
        for url in urls:
            self.assertEqual(self.client.get(url).status_code,404)
        self.assertEqual(self.client.post(self.url('review',sheet)).status_code,404)
        self.client.force_login(self.user)
        Document.objects.filter(pk=sheet.document_id).update(status='disabled')
        self.assertEqual(self.client.get(urls[1]).status_code,404)
        self.assertEqual(self.client.get(urls[2]).status_code,404)
        sheet.document.delete()
        self.assertFalse(DrawingSheet.objects.exists())

    def test_impact_aliases_cycles_and_revision_differences(self):
        a=self.sheet('M-1', bom=[{'item':'1','qty':'2','part_no':'B-1'}])
        b=self.sheet('M-2',bom=[{'item':'2','qty':'1','drawing':'M1'}])
        c=self.sheet('M-1',rev='B',bom=[{'item':'1','qty':'3','part_no':'B-1'}])
        x=self.sheet('B-1',bom=[{'item':'3','drawing':'M-2'}])
        self.assertEqual(catalog.find([a,b,c,x],'B1','parents'),[a,c])
        self.assertEqual(catalog.find([a,b,c,x],'B-1','impact'),[a,c,b])
        self.assertFalse(catalog.find([a,b,c,x],'B-10','impact'))
        self.assertEqual({v[2] for v in catalog.compare(a,c)}, {'revision','qty'})
        resp=self.client.get(self.url('detail',c),{'compare':a.pk})
        self.assertEqual(len(resp.context['changes']),2)
        self.assertEqual(self.client.get(self.url('detail',a),{'compare':b.pk}).status_code,404)

    def test_review_corrections_and_optimistic_lock(self):
        sheet=self.sheet()
        url=self.url('review',sheet)
        stamp=sheet.updated_at.isoformat()
        self.assertEqual(self.client.post(url,{'action':'review','version':stamp}).status_code,302)
        sheet.refresh_from_db()
        self.assertEqual(sheet.reviewed_by,self.user)
        self.assertEqual(self.client.post(url,{'action':'reopen','version':stamp}).status_code,409)
        with patch('kb.pipeline.process_document_async') as enqueue, self.captureOnCommitCallbacks(execute=True):
            resp=self.client.post(url,{'action':'correct','path':'title.drawing','drawing':'X-3',
                                       'version':sheet.updated_at.isoformat()})
        self.assertRedirects(resp,self.manage,fetch_redirect_response=False)
        enqueue.assert_called_once()
        sheet.refresh_from_db()
        self.assertEqual(sheet.data['title']['drawing'],'X-3')
        self.assertIsNone(sheet.reviewed_at)
        self.assertEqual(sheet.document.status,'pending')

    def test_lookup_uses_real_scoped_evidence(self):
        s=self.sheet(bom=[{'item':'1','qty':'3','part_no':'M-30'}])
        libraries=KnowledgeBase.objects.filter(pk__in=[self.kb.pk,s.document.kb_id])
        chunks,_=pipeline._document_text_chunks(s.document,s.document.md_content,'drawing.pdf')
        indexed=[dict(text=c.page_content,section=c.metadata['section'],chunk_id='test') for c in chunks]
        selection=RagSelection(lambda k: True,[],[])
        tool=catalog.lookup_tool(libraries,lambda k:[s.document.kb.slug],lambda k:True,selection)
        with patch('kb.keyword_index.get_chunks',return_value=indexed):
            res=json.loads(tool(self.kb.slug,'M-30','parents'))
            self.assertEqual(res['matching_sheets'],1)
            self.assertIn('M-30',str(selection.read([res['candidates'][0]['candidate_id']])))
        self.assertNotIn('M-30',tool('invalid','M-30'))

    def test_invalid_regions_conflicts_and_unsafe_text(self):
        d=reader.normalise({'kind':'part','title':{'drawing':'Y-2','box':[1,20,3,4],
                         'title':'<img src=x>','revision':'D'}, 'revisions':[{'rev':'C'}],
                         'views':[{'view':'Front','balloons':'1,2'}]})
        self.assertNotIn('box',d['title'])
        self.assertEqual(len(reader.checks(d)),3)
        self.assertNotIn('<img',reader.document_text([DrawingSheet(data=d,page=1)])[0])
        with self.assertRaises(ValueError):
            reader.normalise({'kind':'part','title':{}})

    def test_same_title_same_slide_has_distinct_evidence(self):
        sheet = self.sheet('P1', notes=[{'text': 'First component'}])
        doc = sheet.document
        sheet.data['title']['title'] = '相同标题'
        sheet.save()
        other = DrawingSheet.objects.create(document=doc, page=1, image='c'*64+'.png',
            data=reader.normalise({'kind': 'part', 'title': {'drawing': 'P2', 'title': '相同标题'},
                                   'notes': [{'text': 'Second component'}]}))
        doc.md_content, _ = reader.document_text([sheet, other])
        doc.save()
        chunks, _ = pipeline._document_text_chunks(doc, doc.md_content, doc.original_name)
        self.assertEqual({c.metadata['section'] for c in chunks}, {'Sheet 1', 'Sheet 2'})
        indexed = [dict(text=c.page_content, section=c.metadata['section'], chunk_id=str(i))
                   for i, c in enumerate(chunks)]
        selection = RagSelection(lambda k: True, [], [])
        tool = catalog.lookup_tool(KnowledgeBase.objects.all(), lambda k: [doc.kb.slug], lambda k: True, selection)
        with patch('kb.keyword_index.get_chunks', return_value=indexed):
            result = json.loads(tool(self.kb.slug, 'P2', 'title'))
            evidence = str(selection.read([row['candidate_id'] for row in result['candidates']]))
            self.assertIn('Second component', evidence)
            self.assertNotIn('First component', evidence)

    def test_bom_identifiers_and_component_materials(self):
        sheet = self.sheet('A', bom=[{'item': '1', 'qty': '2', 'wdc': '0123-045', 'material': 'UHMW'},
                                     {'item': '5', 'qty': '1', 'finish': 'Zinc plated'}])
        self.assertEqual(catalog.find([sheet], '0123045', 'parents'), [sheet])
        self.assertEqual(catalog.find([sheet], 'UHMW', 'specs'), [sheet])
        self.assertIn('BOM 1', sheet.match)
        self.assertTrue(any('gaps' in issue for issue in reader.checks(sheet.data)))
        response = self.client.get(self.url('detail', sheet))
        self.assertContains(response, 'value="specs.material"')
        self.assertNotIn('material', sheet.data['specs'])

    def test_dense_sheet_fallback_and_low_resolution(self):
        image = Image.new('RGB', (620, 360), 'white')
        with patch('kb.config.llm_settings', return_value={'vision': True}), \
             patch('kb.ocr_client.page_regions', return_value=[]), \
             patch('kb.tracker_sheets.invoke', side_effect=[
                 ValueError('token limit'), {'kind': 'assembly', 'title': {'drawing': 'A-12'}},
                 {'bom': [{'item': '1', 'qty': '2', 'part_no': '001'}]},
                 {'views': [{'view': 'Front', 'balloons': '1'}]}]) as invoke:
            data = reader.recognise(image)
        self.assertEqual(invoke.call_count, 4)
        self.assertEqual(data['bom'][0]['part_no'], '001')
        self.assertEqual(data['views'][0]['balloons'], '1')
        self.assertTrue(any('Low resolution' in w for w in data['warnings']))

    def test_missing_drawing_vector_cannot_publish_partial_deck(self):
        from unittest.mock import MagicMock
        doc = self.upload('drawings.pptx', b'test')
        for n in range(2):
            DrawingSheet.objects.create(document=doc, page=n+1, image=str(n)*64+'.png',
                                        data=reader.normalise({'kind': 'part', 'title': {'drawing': str(n)}}))
        md, _ = reader.document_text(doc.drawing_sheets.all())
        with patch('kb.pipeline._chroma_writer') as writer, \
             patch('kb.index_batches.write_batches', return_value=['a', 'b']), \
             patch('kb.keyword_index.add_chunks'), \
             patch('kb.pipeline._image_chunks', return_value=[(MagicMock(metadata={'image': '0'*64+'.png'}), None)]), \
             patch('kb.pipeline._index_image_chunks', return_value=1):
            writer.return_value.__enter__.return_value._collection.metadata = {}
            with self.assertRaisesRegex(ValueError, '图纸画面索引未完成'):
                pipeline.run_indexing(md, doc.kb.slug, doc.original_name, doc.pk)


    def test_final_assembly_is_not_counted_as_direct_use(self):
        child = self.sheet('P-80')
        child.data['title'].update(next_assembly='MODULE-2', final_assembly='RIDE-1')
        module = self.sheet('MODULE-2')
        final = self.sheet('RIDE-1')
        scope = [final, module, child]
        self.assertEqual(catalog.find(scope, 'P80', 'parents'), [module])
        self.assertEqual(catalog.find(scope, 'P80', 'impact'), [module, final])
        self.assertTrue(final.match.startswith('Final assembly'))
        module.data['title']['next_assembly'] = 'RIDE-1'
        self.assertEqual(catalog.find(scope, 'P80', 'impact'), [module, final])
        self.assertTrue(final.match.startswith('2 · '))

    def test_application_grid_tracks_empty_unreadable_and_multiple_rows(self):
        from PIL import ImageDraw
        from kb.drawing_assemblies import assembly_grid, reconcile, read_assemblies

        image = Image.new('RGB', (1240, 850), 'white')
        pen = ImageDraw.Draw(image)
        for x in [500, 600, 700]:
            pen.line((x, 700, x, 764 if x == 600 else 780), fill='black')
        for y in range(700, 765, 16):
            pen.line((500, y, 700, y), fill='black')
        for x, y in [(510, 721), (510, 737), (512, 754), (610, 754)]:
            pen.rectangle((x, y, x+63, y+3), fill='black')
        grid = assembly_grid(image)
        self.assertEqual(grid.columns, (500, 600, 700))
        self.assertIsNone(assembly_grid(Image.new('RGB', (1240, 850), 'white')))
        data = reader.normalise({'kind': 'part', 'title': {'drawing': 'X-456'}})
        reading = dict(labels_visible=True, next_assembly=['X-012', 'X-013'], final_assembly=[])
        with patch('kb.tracker_sheets.invoke', return_value=reading):
            read_assemblies(data, image)
        self.assertEqual(data['title']['next_assembly'], 'X-012 / X-013')
        self.assertEqual(data['assembly_status'], {'final_assembly': 'blank'})
        self.assertIn('title.final_assembly', data['positions'])
        data = reader.normalise({'kind': 'part', 'title': {'drawing': 'X-456', 'next_assembly': 'N/A'}})
        reconcile(data, image, grid, dict(reading, labels_visible=False))
        self.assertNotIn('assembly_status', data)
        reconcile(data, image, grid, dict(reading, uncertain=['next_assembly']))
        self.assertNotIn('next_assembly', data['title'])
        self.assertEqual(data['assembly_status']['next_assembly'], 'uncertain')
        self.assertTrue(any('Next assembly' in s for s in reader.checks(data)))

    def test_assembly_review_anchors_and_where_used(self):
        child = self.sheet('A-0001')
        parent = self.sheet('ABCDEFUVW0550')
        child.data['title']['next_assembly'] = 'ABC DEFUVW0550 / 0551'
        child.data['assembly_status'] = {'final_assembly': 'uncertain'}
        child.data['positions'] = {'title.final_assembly': [10, 80, 88, 95]}
        child.save()
        self.assertEqual(catalog.find([parent, child], 'A0001', 'parents'), [parent])
        self.assertEqual(catalog.find([parent, child], 'ABC DEFUVW0550', 'number'), [parent])
        resp = self.client.get(self.url('detail', child))
        self.assertContains(resp, 'mode=number&amp;q=ABCDEFUVW0551')
        self.assertContains(resp, 'data-locate="10,80,88,95"')
        self.assertContains(resp, '识别不确定')
        self.assertContains(resp, 'value="title.final_assembly"', count=1)
        child.data['assembly_status']['next_assembly'] = 'conflict'
        self.assertFalse(catalog.find([parent, child], 'A0001', 'parents'))
        with patch('kb.pipeline.process_document_async'):
            self.client.post(self.url('review', child), {'action': 'correct', 'path': 'title.final_assembly',
                             'final_assembly': 'X-003', 'version': child.updated_at.isoformat()})
        child.refresh_from_db()
        self.assertNotIn('final_assembly', child.data['assembly_status'])
        self.assertIn('title.final_assembly', child.data['positions'])

    def drawing_tools(self, user, **kwargs):
        from kb.agent import _build_agent
        with patch('langchain.agents.create_agent', side_effect=lambda **params: params['tools']), \
             patch('kb.agent._get_llm', return_value=object()):
            tools = _build_agent('', 'drawing-agent', {}, 5, None, relationship_user_id=user.pk, **kwargs)
        return {f.__name__: f for f in tools}

    def test_agent_direct_tools_scope_and_citations(self):
        from kb.publication import validate_sources
        sheet = self.sheet('A-008', specs={'material': 'UHMW', 'finish': 'Note 3'},
                           bom=[{'item': '01', 'qty': '2', 'description': 'Bolt', 'part_no': '0012'},
                                {'item': '02', 'qty': '5', 'description': 'Nut', 'wdc': '375-02'}])
        sheet.data['title']['vendor_no'] = 'V-091'
        sheet.save()
        doc = sheet.document
        doc.md_content, _ = reader.document_text([sheet])
        doc.save()
        indexed, _ = pipeline._document_text_chunks(doc, doc.md_content, doc.original_name)
        rows = [dict(text=chunk.page_content, section=chunk.metadata['section'], chunk_id=str(i))
                for i, chunk in enumerate(indexed)]
        citations, evidence, state = [], [], {}
        tools = self.drawing_tools(self.user, citations=citations, evidence=evidence, retrieval_state=state,
                                   search_scope={'kb': self.kb.slug})
        with patch('kb.keyword_index.get_chunks', return_value=rows), \
             patch('kb.tracker_sheets.invoke', side_effect=AssertionError('no inference')), \
             patch('kb.retriever.search', side_effect=AssertionError('no semantic search')):
            info = json.loads(tools['drawing_info']('v091'))
            self.assertEqual(info['sheets'][0]['specs']['material'], 'UHMW')
            self.assertEqual(info['sheets'][0]['source_url'], self.url('detail', sheet))
            self.assertFalse(info['sheets'][0]['reviewed'])
            self.assertFalse(info['needs_selection'])
            self.assertEqual(citations[0]['doc_id'], str(doc.pk))
            self.assertTrue(evidence and validate_sources(evidence, self.user.pk))
            bom = tools['drawing_bom']
            self.assertEqual(json.loads(bom('A008', item='01'))['sheets'][0]['bom'][0]['qty'], '2')
            self.assertEqual(json.loads(bom('A008', part_no='37502'))['sheets'][0]['bom'][0]['item'], '02')
            self.assertEqual(json.loads(bom('A008', part_no='12'))['sheets'][0]['matching_rows'], 0)
            self.assertEqual(json.loads(bom('A008', limit=1))['sheets'][0]['next_offset'], 1)
            self.assertEqual(json.loads(bom('A008', offset=1))['sheets'][0]['bom'][0]['item'], '02')
            self.assertIn('error', json.loads(bom('A008', offset=-1)))
            self.assertTrue(state['finalized'])
            self.assertFalse(json.loads(bom('A008', revision='B'))['sheets'])
            self.assertFalse(json.loads(bom('A008', sheet_id=9999))['sheets'])
            self.assertNotIn('Bolt', bom('A008', kb_slug='other'))
            Document.objects.filter(pk=doc.pk).update(status='disabled')
            self.assertFalse(json.loads(bom('A008'))['sheets'])
            self.assertFalse(validate_sources(evidence, self.user.pk))
        stranger = get_user_model().objects.create_user('no-drawings', is_staff=True)
        self.assertNotIn('drawing_info', self.drawing_tools(stranger))
        self.assertNotIn('drawing_bom', self.drawing_tools(self.user, allowed_kb_slugs=[]))
