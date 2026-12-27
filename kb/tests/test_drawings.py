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

    def test_indexed_sheets_preserve_visibility_revisions_and_aliases_on_every_write(self):
        from django.db.models import F
        from kb.drawing_sets import related_ids

        sheet = self.sheet()
        doc = sheet.document
        def new(page, number, revision, vendor=""):
            return DrawingSheet(document=doc, page=page, data={"kind": "assembly", "title": {
                "drawing": number, "vendor_no": vendor, "revision": revision,
            }})

        two, three, single, hidden = DrawingSheet.objects.bulk_create([
            new(2, "A-42", "A", "X-07"), new(3, "A-42", "B"), new(4, "A-42", ""), new(5, "A-42", "A"),
        ])
        visible = catalog.available(KnowledgeBase.objects.filter(pk=doc.kb_id)).exclude(pk=hidden.pk)
        self.assertEqual(related_ids(visible, number="X07"), [sheet.pk, two.pk, three.pk])
        self.assertEqual(related_ids(visible, number="X07", revision="a"), [sheet.pk, two.pk])
        self.assertEqual(related_ids(visible, sheet_id=single.pk), [single.pk])
        self.assertEqual(related_ids(visible, sheet_id=hidden.pk), [])
        two.data["title"]["article"] = "Y-07"
        two.save(update_fields=["data"])
        self.assertEqual(related_ids(visible, number="Y07"), [sheet.pk, two.pk, three.pk])
        two.data["title"]["article"] = "Z-07"
        DrawingSheet.objects.bulk_update([two], ["data"])
        self.assertEqual(related_ids(visible, number="Y07"), [])
        self.assertEqual(related_ids(visible, number="Z07"), [sheet.pk, two.pk, three.pk])
        long = "L" * 160
        visible.filter(pk=two.pk).update(data=new(2, long+"X", "A").data)
        visible.filter(pk=three.pk).update(data=new(3, long+"Y", "A").data)
        self.assertEqual(related_ids(visible, number=long+"X"), [two.pk])
        visible.filter(pk=two.pk).update(data=F("data"))
        self.assertEqual(related_ids(visible, number=long+"X"), [two.pk])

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

    def test_ai_sheet_is_ready_without_confirmation_or_fabricated_review(self):
        sheet = self.sheet(bom=[{"item": "1", "qty": "3"}])
        for url in (self.list_url, self.url("detail", sheet)):
            response = self.client.get(url)
            self.assertContains(response, "AI 已识别")
            self.assertNotContains(response, "待复核")
            self.assertNotContains(response, "标记已复核")
        sheet.refresh_from_db()
        self.assertIsNone(sheet.reviewed_at)

    def test_drawing_detail_retry_only_fills_missing_values_on_same_sheet(self):
        image = Image.new("RGB", (650, 450), "white")
        for drawing in ("X-1", "X-2"):
            first = {"kind": "assembly", "title": {"drawing": "X-1", "title": "Rail"}}
            detail = {"kind": "assembly", "title": {"drawing": drawing, "title": "Changed", "revision": "C"},
                      "bom": [{"item": "01", "qty": "4"}]}
            with patch("kb.config.llm_settings", return_value={"vision": True}), \
                    patch("kb.tracker_sheets.invoke", side_effect=[first, detail]) as invoke:
                data = reader.normalise(reader.read_sheet(image))
            self.assertEqual(invoke.call_count, 2)
            self.assertEqual(data["title"]["title"], "Rail")
            self.assertEqual(data["title"].get("revision"), "C" if drawing == "X-1" else None)
            self.assertEqual(bool(data["bom"]), drawing == "X-1")

    def test_repeated_bom_material_uses_the_other_cells_in_each_pdf_row(self):
        from kb.pdf_pages import PdfPages
        from kb.drawing_views import sections
        rows = [{'item': str(i+1), 'description': label, 'part_no': str(3033290+i),
                 'material': 'X2CrNiMo17-12-2'} for i, label in enumerate(('Wear bush', 'Locking Plate'))]
        text = [(x, y, value, 10) for y, row in zip((100, 125), rows)
                for x, value in zip((30, 72, 205, 300), row.values())]
        doc = self.upload('axle.pdf', build_pdf([{'text': text}]))
        data = reader.normalise({'kind': 'assembly', 'bom': rows})
        sheet = DrawingSheet.objects.create(document=doc, page=1, data=data)
        _, _, legacy = next(group for group in sections(sheet) if group[0] == 'bom')
        self.assertTrue(all(r['box'] and not r['estimated'] for r in legacy))
        self.assertNotIn('positions', data)
        with PdfPages(doc.file.path) as pdf:
            reader.locate(data, [], pdf=pdf)
        first, second = (data['positions'][f'bom.{i}'] for i in range(2))
        self.assertLess(first[3], second[1])
        self.assertGreater(first[2]-first[0], 400)

    def test_pdf_headers_correct_swapped_identifiers_only_with_two_aligned_values(self):
        from kb.pdf_pages import PdfPages
        from kb.drawing_layout import pdf_rows
        rows = [{'item':'5', 'qty':'1', 'part_no':'60350-52-0014', 'drawing':'3033295'},
                {'item':'2', 'qty':'2', 'part_no':'3033292', 'drawing':'60350-52-0011'}]
        text = [(x, y, cell, 10) for y, cells in [
            (95, ('5','1','60350-52-0014','3033295')),
            (120, ('2','2','60350-52-0011','3033292')),
            (145, ('Item','Qty','Drawing','Part nr'))] for x, cell in zip((30,100,180,320), cells)]
        doc = self.upload('header.pdf', build_pdf([{'text': text}]))
        with PdfPages(doc.file.path) as pdf:
            pdf_rows(pdf, 0, rows)
            self.assertEqual(rows[0]['part_no'], '60350-52-0014')  # Display never mutates a reading.
            pdf_rows(pdf, 0, rows, check_columns=True)
        self.assertEqual([r['part_no'] for r in rows], ['3033295','3033292'])
        self.assertEqual([r['drawing'] for r in rows], ['60350-52-0014','60350-52-0011'])

    def test_shared_material_is_not_a_unique_locator_even_when_ocr_only_read_it_once(self):
        data = reader.normalise({'kind':'assembly', 'bom':[
            {'item':'5', 'material':'X2CrNiMo17-12-2', 'description':'Locking Plate'},
            {'item':'2', 'material':'X2CrNiMo17-12-2', 'description':'Wear bush'}]})
        reader.locate(data, [{'content':'X2CrNiMo17-12-2','bbox':[105,10,190,40]},
                             {'content':'Wear bush','bbox':[40,60,100,86]}])
        self.assertEqual(data['positions'], {'bom.1':[40,60,100,86]})

    def test_layout_read_adds_an_unlabelled_view_and_one_missing_row_never_a_gap_or_variant(self):
        from PIL import ImageDraw
        image = Image.new('RGB', (1000, 800), 'white')
        draw = ImageDraw.Draw(image)
        for x in (520, 580, 640, 940):
            draw.line((x, 480, x, 560), fill='black')
        for y in (480, 500, 520, 540, 560):
            draw.line((520, y, 940, y), fill='black')
        first = {'kind': 'assembly', 'title': {'drawing':'X-1','revision':'B','sheet':'1/1','title':'Axle'},
                 'views': [{'view': 'A-A', 'balloons': '1,2,3,4'}],
                 'bom': [{'item':'03', 'qty':'1'}, {'item':'01', 'qty':'2'}]}
        detail = {'views': [{'index':1, 'box':[30, 20, 200, 320]},
                            {'index':0, 'description':'Side projection', 'box':[240, 20, 410, 320]},
                            {'index':0, 'description':'Duplicate', 'box':[32, 25, 200, 321]},
                            {'index':0, 'description':'Out of bounds', 'box':[0, 100, 1100, 450]}],
                  'tables': [{'grid':1, 'items':['03', '02', '01', '']}],
                  'bom': [{'item':'02','description':'Wear bush','qty':'3'}, {'item':'01','qty':'4'},
                          {'item':'04'}, {'item':'05','qty':'4','box':[50, 300, 275, 325]}]}
        with patch('kb.config.llm_settings', return_value={'vision':True}), \
             patch('kb.tracker_sheets.invoke', side_effect=[first,detail]) as invoke:
            data = reader.read_sheet(image)
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual([v['box'] for v in data['views']], [[30,20,200,320], [240,20,410,320]])
        self.assertNotIn('view', data['views'][1])
        self.assertEqual([r['item'] for r in data['bom']], ['03', '01', '02'])
        self.assertEqual(data['bom'][1]['qty'], '2')
        self.assertEqual(data['bom'][2]['box'], [520,625,940,650])
        self.assertEqual(data['bom'][0]['box'], [520,600,940,625])
        reader.locate(data, [{'content':'Side projection', 'bbox':[240, 300, 410, 320]}])
        self.assertNotIn('views.1', data['positions'])

    def test_layout_ignores_shifted_or_duplicate_column_and_preserves_box_only_views(self):
        from kb.drawing_layout import merge_layout
        data = reader.normalise({'kind':'assembly', 'views':[{'box':[100,100,300,300]}],
                                 'bom':[{'item':'1'}, {'item':'2'}]})
        self.assertNotIn('view', data['views'][0])
        self.assertEqual(data['views'][0]['box'], [100,100,300,300])
        grids = [([[0,0,500,10], [0,10,500,20], [0,20,500,40]], None)]
        for items in (['', '2', '1'], ['2','2',''], ['1','2'], ['1','2','3']):
            merge_layout(data, {'tables':[{'grid':1,'items':items}]}, grids)
            self.assertFalse(any('box' in r for r in data['bom']))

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
                 {'views': [{'view': 'Front', 'balloons': '1'}]},
                 {'views': [{'index': 1, 'box': [50, 80, 380, 420]}]}]) as invoke:
            data = reader.recognise(image)
        self.assertEqual(invoke.call_count, 5)
        self.assertEqual(data['views'][0]['box'], [50, 80, 380, 420])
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

    def drawing_pdf(self, name, *pages):
        """Create indexed test sheets in PDF order, independent of printed sheet order."""
        raw = build_pdf([{'text': [(12, 24, f'{name} {i}', 12)]} for i in range(len(pages))])
        doc = self.upload(name, raw)
        sheets = []
        for page, source in enumerate(pages, 1):
            fields = dict(source)
            title = {'drawing': 'M-100', 'revision': 'A', 'sheet': fields.pop('sheet'),
                     **fields.pop('title', {})}
            data = reader.normalise(dict(kind='assembly', title=title, **fields))
            sheets.append(DrawingSheet.objects.create(document=doc, page=page, data=data))
        doc.md_content, _ = reader.document_text(sheets)
        doc.status = Document.Status.COMPLETED
        doc.save()
        chunks, _ = pipeline._document_text_chunks(doc, doc.md_content, doc.original_name)
        if not hasattr(self, 'drawing_index'):
            self.drawing_index = {}
            self.enterContext(patch('kb.keyword_index.get_chunks',
                                    side_effect=lambda lib, name, *, document_id: self.drawing_index[(lib, name, document_id)]))
        self.drawing_index[(doc.kb.slug, name, doc.pk)] = [
            dict(text=c.page_content, section=c.metadata['section'], chunk_id=str(i))
            for i, c in enumerate(chunks)]
        return sheets

    def test_show_view_images_only_for_requested_views_with_one_citation_per_sheet(self):
        from kb.publication import validate_sources, visible_citations
        first, second = self.drawing_pdf('views.pdf',
            {'sheet': '2/2', 'views': [{'view': 'SECTION A-A', 'box': [10, 50, 380, 480]},
                                      {'view': 'DETAIL B', 'box': [400, 70, 710, 440]}]},
            {'sheet': '1/2', 'views': [{'view': 'FRONT', 'box': [20, 50, 910, 900]}]})
        selection = RagSelection(lambda k: True, [], [])
        from kb.drawing_tools import direct_tools
        tools = {t.__name__: t for t in direct_tools(KnowledgeBase.objects.all(), None, lambda k: True, selection)}
        with patch('kb.retriever.search', side_effect=AssertionError('no vector search')):
            result = json.loads(tools['drawing_views']('M100', view='剖视图', revision='A', sheet_number=2))
        self.assertFalse(result['needs_selection'])
        self.assertEqual([v['view'] for v in result['views']], ['SECTION A-A'])
        self.assertTrue(result['views'][0]['image_available'])
        self.assertEqual(len(selection.citations), 1)
        url, = selection.citations[0]['images']
        self.assertIn(f'target=d.{first.pk}.views.0&', url)
        image = self.client.get(url)
        self.assertEqual(image['Content-Type'], 'image/png')
        self.assertIn('no-store', image['Cache-Control'])
        with Image.open(BytesIO(image.content)) as preview:
            self.assertAlmostEqual(preview.width/preview.height, 595*.39/(842*.45), places=2)
        self.assertTrue(visible_citations(selection.citations, self.user))
        self.assertTrue(validate_sources(selection.evidence, self.user.pk))
        json.loads(tools['drawing_views'](sheet_id=first.pk))
        self.assertEqual(len(selection.citations), 1)
        self.assertEqual(len(selection.citations[0]['images']), 2)
        json.loads(tools['drawing_views'](sheet_id=second.pk))
        self.assertEqual(len(selection.citations), 2)
        self.assertEqual(len(selection.citations[1]['images']), 1)
        # An ordinary text selection in a subsequent turn cannot replay the crops.
        followup = RagSelection(lambda k: True, [], [], saved=selection.snapshot())
        followup.select(result['selected_candidate_ids'])
        self.assertEqual(followup.citations[0]['images'], [])
        self.assertEqual(self.client.get(url.replace('views.0', 'title.drawing')).status_code, 404)
        self.assertEqual(self.client.get(url.replace('views.0', 'views.99')).status_code, 404)
        self.assertEqual(self.client.get(url.replace('image=', 'image=x')).status_code, 404)
        self.client.force_login(get_user_model().objects.create_user('other-view'))
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.user)
        first.data['views'][0]['box'][2] = 405
        first.save()
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_view_fallback_does_not_crop_labels_and_can_select_unlabelled_views(self):
        sheet, = self.drawing_pdf('other.pdf', {'sheet': '1/1', 'views': [
            {'view': 'DETAIL B'}, {'box': [510, 500, 810, 890]}]})
        sheet.data['positions'] = {'views.0': [110, 610, 140, 630]}
        sheet.save()
        citations = []
        tools = self.drawing_tools(self.user, citations=citations)
        views = tools['drawing_views']
        missing = json.loads(views('M100', view='A'))
        self.assertEqual(missing['views'], [])
        self.assertEqual(len(missing['available_views']), 2)
        self.assertFalse(citations)
        self.assertFalse(json.loads(views('M100', view='DETAIL B'))['views'][0]['image_available'])
        self.assertEqual(citations[0]['images'], [])
        self.assertEqual(json.loads(views('M100', revision='D'))['views'], [])
        result = json.loads(views(sheet_id=sheet.pk, view_number=2))
        self.assertTrue(result['views'][0]['image_available'])
        url, = citations[0]['images']
        self.assertIn('views.1', url)
        self.assertEqual(self.client.get(url.replace('views.1', 'views.0')).status_code, 404)
        Path(sheet.document.file.path).write_bytes(build_pdf([{'text': [(40, 40, 'replacement', 14)]}]))
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_mixed_pdf_and_register_navigation(self):
        two, other, one = self.drawing_pdf('package.pdf',
            {'sheet': 'SHEET 02 OF 03', 'title': {'title': 'Detail'}, 'notes': [{'text': 'Tag x012'}]},
            {'sheet': '1/1', 'title': {'drawing': 'M-101', 'vendor_no': 'M-100'}},
            {'sheet': '1/3', 'title': {'title': 'Overall'}})
        page = self.client.get(self.list_url)
        self.assertEqual((page.context['count'], page.context['page_count'], page.context['incomplete']), (2, 3, 1))
        self.assertEqual(page.context['page'].paginator.count, 2)
        self.assertEqual(self.client.get(self.list_url, {'mode': 'missing'}).context['page'].paginator.count, 1)
        result = self.client.get(self.list_url, {'q': 'x012'})
        self.assertContains(result, 'Overall')
        self.assertContains(result, self.url('detail', two))
        detail = self.client.get(self.url('detail', two))
        self.assertEqual(detail.context['version'].primary, one)
        self.assertEqual(detail.context['version'].missing, [3])
        self.assertContains(detail, self.url('detail', one))
        self.assertNotContains(detail, self.url('detail', other))
        self.assertEqual(self.client.get(self.url('detail', two), {'compare': other.pk}).status_code, 404)
        third, = self.drawing_pdf('extra.pdf', {'sheet': '第3张 共3张'})
        self.assertTrue(self.client.get(self.url('detail', two)).context['version'].complete)
        Document.objects.filter(pk=third.document_id).update(status=Document.Status.DISABLED)
        self.assertEqual(self.client.get(self.url('detail', one)).context['version'].missing, [3])

    def test_grouped_answers_with_alias_conflicts_and_links(self):
        row = {'item': '01', 'qty': '2', 'part_no': '001'}
        note = {'number': '1', 'text': 'See stamp'}
        rev = {'rev': 'A', 'change': 'Drawing issued'}
        one, two = self.drawing_pdf('assembly.pdf',
            {'sheet': '1 of 2', 'title': {'vendor_no': 'V-42', 'title': 'Full', 'next_assembly': 'P-1'},
             'bom': [row, {'item': '02', 'qty': '1'}], 'revisions': [rev], 'notes': [note]},
            {'sheet': '2 of 2', 'title': {'title': 'Detail', 'next_assembly': 'P-2'},
             'specs': {'finish': 'Note 1'}, 'notes': [note], 'revisions': [rev],
             'bom': [dict(row, box=[0, 0, 300, 300]), {'item': '02', 'qty': '3'}, {'item': '03', 'qty': '9'}]})
        tools = self.drawing_tools(self.user, search_scope={'kb': self.kb.slug})
        info = json.loads(tools['drawing_info']('V-42'))
        self.assertEqual(info['matching_sheets'], 2)
        v = info['versions'][0]
        self.assertEqual(v['title']['title'], 'Full')
        self.assertEqual(v['next_assembly'], ['P-1', 'P-2'])
        self.assertEqual(v['specs']['finish'], 'Note 1')
        self.assertFalse(v['reviewed'])
        bom = json.loads(tools['drawing_bom']('M100'))['versions'][0]
        self.assertEqual(bom['bom_items'], 3)
        self.assertEqual([r['qty'] for r in bom['bom']], ['2', '1', '3', '9'])
        self.assertEqual([r['conflict'] for r in bom['bom']], [False, True, True, False])
        self.assertEqual([ref['sheet_id'] for ref in bom['bom'][0]['sources']], [one.pk, two.pk])
        page = json.loads(tools['drawing_bom']('M100', offset=3, limit=1))['versions'][0]
        self.assertEqual(page['bom'][0]['item'], '03')
        by_page = json.loads(tools['drawing_bom']('M100', sheet_id=two.pk))
        self.assertTrue(by_page['versions'][0]['partial_read'])
        self.assertEqual(by_page['sheets'][0]['bom'][1]['qty'], '3')
        history = json.loads(tools['drawing_revisions']('M-100'))['versions'][0]['revision_history']
        self.assertEqual(len(history), 1)
        self.assertEqual(len(history[0]['sources']), 2)
        detail = self.client.get(self.url('detail', one))
        self.assertEqual(len(detail.context['version'].groups['notes']), 1)
        self.assertContains(detail, self.url('detail', two) + '#bom.2')

    def test_revision_comparison_pairs_printed_sheets(self):
        a1, a2 = self.drawing_pdf('a.pdf', {'sheet': '1/2'}, {'sheet': '2/2', 'bom': [{'item': '1', 'qty': '2'}]})
        b2, = self.drawing_pdf('b.pdf', {'sheet': '2/2', 'title': {'revision': 'B'},
                                         'bom': [{'item': '1', 'qty': '5'}]})
        self.assertEqual(self.client.get(self.list_url).context['count'], 1)
        changes = self.client.get(self.url('detail', b2), {'compare_revision': a1.pk}).context['revision_changes']
        self.assertEqual(changes[0]['status'], 'only_before')
        self.assertEqual((changes[0]['before_id'], changes[0]['after_id']), (a1.pk, None))
        qty = next(c for c in changes if c.get('field') == 'qty')
        self.assertEqual((qty['before_id'], qty['after_id'], qty['before'], qty['after']), (a2.pk, b2.pk, '2', '5'))
        tools = self.drawing_tools(self.user, search_scope={'kb': self.kb.slug})
        compare = tools['drawing_compare']
        result = json.loads(compare('M-100', 'A', 'B'))
        self.assertEqual(result['changes'], changes)
        self.assertFalse(result['needs_selection'])
        self.assertEqual(len(result['selected_candidate_ids']), 3)
        self.assertEqual(json.loads(compare('M-100', 'A', 'B', sheet_number=2))['matching_changes'], 2)
        self.assertIn('error', json.loads(compare('M-100', 'A', 'X')))
        self.assertIn('error', json.loads(compare('M-100', 'A', 'B', kb_slug='missing')))
        self.assertEqual(json.loads(tools['drawing_sheets']('M-100', revision='B'))['versions'][0]['missing_sheets'], [1])

    def test_ambiguous_keys_totals_and_variants(self):
        from kb.drawing_sets import register
        a, b, c, d, e, f, g, h = self.drawing_pdf('ambiguous.pdf',
            {'sheet': '1/2'}, {'sheet': '2/3'}, {'sheet': '?', 'title': {'revision': '0.1'}},
            {'sheet': '2', 'title': {'revision': '0-1'}}, {'sheet': '1/1', 'title': {'revision': ''}},
            {'sheet': '1/1', 'title': {'revision': '?'}}, {'sheet': '1/1', 'title': {'drawing': 'N/A'}},
            {'sheet': '1/1', 'title': {'drawing': 'N/A'}})
        groups = register([a, b, c, d, e, f, g, h])
        self.assertEqual(len(groups), 5)
        record = next(iter(groups.values()))
        self.assertEqual(len(record.versions), 3)
        self.assertTrue(record.version_for(a).inconsistent)
        self.assertFalse(any(v.complete for v in record.versions))
        same, = self.drawing_pdf('first.pdf', {'sheet': '1/1', 'title': {'drawing': 'X-9'}})
        duplicate = self.sheet('X-9')
        duplicate.document.file = same.document.file
        duplicate.document.save()
        duplicate.data['title']['sheet'] = '1/1'
        duplicate.save()
        v = self.client.get(self.url('detail', same)).context['version']
        self.assertEqual((len(v.sources), v.count, v.variants), (2, 1, False))
        marked, = self.drawing_pdf('marked.pdf', {'sheet': '1/1', 'title': {'drawing': 'X-9'}})
        detail = self.client.get(self.url('detail', same), {'compare': marked.pk})
        self.assertTrue(detail.context['version'].variants)
        self.assertContains(detail, self.url('detail', duplicate))
        self.assertEqual(self.client.get(self.list_url, {'mode': 'variants'}).context['page'].paginator.count, 1)

    def test_large_set_and_read_scope_preserve_item_identity(self):
        repeated = {'item': '01', 'part_no': 'A-123', 'qty': '1'}
        pages = [{'sheet': f'{n}/13', 'bom': [repeated]} for n in range(1, 14)]
        pages[-1]['bom'].append({'item': '02', 'part_no': 'B-765', 'qty': '2'})
        sheets = self.drawing_pdf('large.pdf', *pages)
        tools = self.drawing_tools(self.user, search_scope={'kb': self.kb.slug})
        bom = tools['drawing_bom']
        first = json.loads(bom('M100'))
        self.assertEqual(first['matching_sheets'], 13)
        self.assertEqual(first['next_sheet_offset'], 12)
        self.assertTrue(first['versions'][0]['partial_read'])
        self.assertEqual(first['versions'][0]['bom_items'], 2)
        tail = json.loads(bom('M100', sheet_offset=first['next_sheet_offset']))
        self.assertIsNone(tail['next_sheet_offset'])
        self.assertEqual([r['item'] for r in tail['versions'][0]['bom']], ['02'])
        self.assertEqual(len(json.loads(bom('M100', sheet_id=sheets[-1].pk))['sheets'][0]['bom']), 2)
        self.assertIn('error', json.loads(bom('M100', revision='?')))

    def test_same_number_in_independent_libraries_cannot_form_one_set(self):
        from kb.drawing_sets import register
        one, = self.drawing_pdf('one.pdf', {'sheet': '1/2'})
        two, = self.drawing_pdf('two.pdf', {'sheet': '2/2'})
        other = KnowledgeBase.objects.create(slug='second-library', name='Second', purpose='drawings',
                                             created_by=self.user, visibility='individual', is_folder=True)
        two.document.kb.parent = other
        two.document.kb.save()
        self.assertEqual(len(register([one, two])), 2)
        detail = self.client.get(self.url('detail', one))
        self.assertEqual(detail.context['version'].missing, [2])
        self.assertNotContains(detail, self.url('detail', two))
        self.assertEqual(self.client.get(self.url('detail', two)).status_code, 404)
        tools = self.drawing_tools(self.user, search_scope={'kb': self.kb.slug})
        result = json.loads(tools['drawing_sheets']('M100'))
        self.assertEqual(len(result['versions']), 1)
        self.assertEqual(result['versions'][0]['missing_sheets'], [2])
        self.assertNotIn('two.pdf', str(result))

    def test_field_citations_on_one_sheet_and_filtered_bom_on_another(self):
        from kb.citation_numbers import annotate_citations, numbered_evidence, source_map
        from kb.publication import citation_key, visible_citations
        first, second = self.drawing_pdf('focus.pdf',
            {'sheet': '2/2', 'title': {'next_assembly': 'N-123', 'final_assembly': 'F-456'},
             'specs': {'material': 'UHMW', 'finish': 'Note 3', 'box': [1, 2, 180, 80]}},
            {'sheet': '1/2', 'bom': [{'item': '02', 'qty': '9'},
                                     {'item': '03', 'qty': '6', 'box': [30, 390, 900, 415]}]})
        first.data['positions'] = {'specs.material': [10, 20, 140, 60], 'title.next_assembly': [100, 800, 220, 900]}
        first.save()
        citations, evidence = [], []
        tools = self.drawing_tools(self.user, citations=citations, evidence=evidence, search_scope={'kb': self.kb.slug})
        tools['drawing_info']('M-100', sheet_id=first.pk, fields=['material', 'next_assembly', 'final_assembly'])
        registry = {}
        annotate_citations(citations, registry=registry)
        self.assertEqual(len(citations), 1)
        ref = citations[0]['source_focus']
        self.assertEqual(ref['id'], f'd.{first.pk}.page')
        self.assertEqual({f['label'] for f in ref['fields']}, {'Material', 'Next assembly', 'Final assembly'})
        source, = source_map(citations)
        self.assertEqual((source['sheet_id'], source['page'], source['sheet'], source['revision'], source['value']),
                         (first.pk, 1, '2/2', 'A', 'M-100'))
        numbered = numbered_evidence(evidence, citations)
        self.assertEqual({e['citation_number'] for e in numbered}, {1})
        self.assertEqual([e['text'] for e in evidence], [e['text'] for e in numbered])
        tools['drawing_bom']('M-100', sheet_id=second.pk, item='03')
        annotate_citations(citations, registry=registry)
        self.assertTrue(visible_citations(citations, self.user))
        self.assertEqual([c['citation_number'] for c in citations], [1, 2])
        self.assertEqual(len({citation_key(c) for c in citations}), 2)
        self.assertEqual({e['citation_number'] for e in numbered_evidence(evidence, citations)}, {1, 2})
        refs = {f['label']: {**c['source_focus'], **f} for c in citations for f in c['source_focus']['fields']}
        self.assertNotIn('BOM 02', refs)
        self.assertEqual(refs['BOM 03']['value'], '×6')
        url = reverse('kb:source_focus', args=[first.document_id])

        def params(name):
            return {'target': refs[name]['id'], 'v': refs[name]['version']}

        page = self.client.get(url, {'target': ref['id'], 'v': ref['version']}).json()
        self.assertEqual(page['blocks'], [])
        self.assertEqual(page['original_url'], self.url('detail', first))
        a = self.client.get(url, params('Material')).json()
        self.assertEqual(a['image_url'], page['image_url'])
        b = self.client.get(url, params('Next assembly')).json()
        self.assertEqual(a['image_url'], b['image_url'])
        self.assertEqual(a['blocks'][0]['bbox'], [10, 20, 140, 60])
        self.assertEqual(b['blocks'][0]['bbox'], [100, 800, 220, 900])
        self.assertEqual(a['source_pages'], [0])
        self.assertFalse(a['reviewed'])
        self.assertEqual(self.client.get(a['image_url'])['Content-Type'], 'image/png')
        self.assertEqual(self.client.get(url, params('Final assembly')).json()['blocks'], [])
        row = self.client.get(url, params('BOM 03')).json()
        self.assertEqual(row['source_pages'], [1])
        self.assertEqual(row['location_precision'], 'estimated')
        self.assertEqual(row['blocks'][0]['bbox'], [30, 390, 900, 415])
        self.assertNotEqual(row['image_url'], a['image_url'])
        other = self.upload('unrelated.pdf')
        other.status = 'completed'
        other.save()
        self.assertEqual(self.client.get(reverse('kb:source_focus', args=[other.pk]), params('Material')).status_code, 404)
        self.client.force_login(get_user_model().objects.create_user('no-focus'))
        self.assertEqual(self.client.get(url, params('Material')).status_code, 404)
        self.client.force_login(self.user)
        first.data['specs']['material'] = 'Steel'
        first.save()
        self.assertEqual(self.client.get(url, params('Material')).status_code, 404)
        self.assertEqual(self.client.get(a['image_url']).status_code, 404)

    def test_bom_skips_unrelated_sheets_but_retains_evidence_for_no_matches(self):
        one, two = self.drawing_pdf('set.pdf',
            {'sheet':'1/2', 'bom':[{'item':'5', 'qty':'1', 'description':'Locking Plate'}]},
            {'sheet':'2/2', 'notes':[{'text':'Wear limits'}]})
        citations = []
        tools = self.drawing_tools(self.user, citations=citations, search_scope={'kb': self.kb.slug})
        result = json.loads(tools['drawing_bom']('M100'))
        self.assertEqual(result['matching_sheets'], 2)
        self.assertEqual([s['sheet_id'] for s in result['sheets']], [one.pk])
        self.assertEqual([c['source_focus']['id'] for c in citations], [f'd.{one.pk}.page'])
        result = json.loads(tools['drawing_bom']('M100', item='99'))
        self.assertEqual(result['versions'][0]['matching_rows'], 0)
        self.assertCountEqual([c['source_focus']['id'] for c in citations],
                              [f'd.{one.pk}.page', f'd.{two.pk}.page'])

    def test_large_bom_keeps_all_selected_locations_under_one_citation(self):
        from kb.citation_numbers import annotate_citations, numbered_evidence, source_map
        sheet, = self.drawing_pdf('large.pdf', {'sheet': '1/1', 'bom': [
            {'item': str(i+1), 'qty': '2'} for i in range(105)]})
        citations, evidence = [], []
        tools = self.drawing_tools(self.user, citations=citations, evidence=evidence, search_scope={'kb': self.kb.slug})
        for offset in (0, 30, 60, 90):
            result = json.loads(tools['drawing_bom']('M-100', sheet_id=sheet.pk, offset=offset))
            self.assertFalse(result.get('needs_selection', True), result.get('error'))
        annotate_citations(citations)
        citation, = citations
        self.assertCountEqual([f['id'] for f in citation['source_focus']['fields']],
                              [f'd.{sheet.pk}.bom.{i}' for i in range(105)])
        self.assertEqual(len(citation['candidate_ids']), len(evidence))
        self.assertEqual({e['citation_number'] for e in numbered_evidence(evidence, citations)}, {1})
        self.assertLess(len(json.dumps(source_map(citations))), 500)

    def test_bom_anchor_expands_only_along_the_matching_row(self):
        from kb.source_focus import drawing_box, ruled_row
        from PIL import ImageDraw
        doc = self.upload('parts.pdf', build_pdf([{'text': [(40, 100, '7', 10), (90, 100, '12', 10),
             (180, 100, 'Steel bolt', 10), (400, 100, 'T-12345', 10), (40, 125, '6', 10)]}]))
        fields = {'item': '7', 'qty': '12', 'description': 'Steel bolt', 'part_no': 'T-12345'}
        data = reader.normalise({'kind': 'assembly', 'title': {'drawing': 'X-1'}, 'bom': [fields]})
        sheet = DrawingSheet.objects.create(document=doc, page=1, data=data)
        bbox, precision = drawing_box(sheet, 'bom.0', fields, None)
        self.assertEqual(precision, 'row')
        self.assertLess(bbox[0], 70)
        self.assertGreater(bbox[2], 700)
        self.assertLess(bbox[3], 142)
        image = Image.new('RGB', (1000, 1000), 'white')
        self.assertIsNone(ruled_row(image, [500, 102, 580, 118]))
        draw = ImageDraw.Draw(image)
        for y in (100, 120, 140):
            draw.line((300, y, 870, y), fill='black')
        self.assertEqual(ruled_row(image, [500, 102, 580, 118]), [300, 100, 870, 120])

    def test_drawing_lookup_limits_locations_to_selected_matching_notes(self):
        sheet, = self.drawing_pdf('notes.pdf', {'sheet': '1/1', 'notes': [
            {'text': 'Clean surface'}, {'number': '3', 'text': 'Apply lubricant', 'box': [1, 2, 150, 36]}]})
        sel = RagSelection(lambda k: True, [], [])
        lookup = catalog.lookup_tool(KnowledgeBase.objects.all(), lambda k: [sheet.document.kb.slug], lambda k: True, sel)
        matches = json.loads(lookup(self.kb.slug, query='lubricant', mode='notes'))
        ids = [c['candidate_id'] for c in matches['candidates']]
        sel.read(ids)
        sel.select(ids)
        citation, = sel.citations
        self.assertEqual([f['label'] for f in citation['source_focus']['fields']], ['Note 3'])

    def test_regular_search_retains_the_selected_sheet_and_ignores_invalid_coordinates(self):
        first, second = self.drawing_pdf('views.pdf', {'sheet': '1/2'},
            {'sheet': '2/2', 'dimensions': [{'callout': '42 mm'}]})
        second.data['positions'] = {'dimensions.0': [20, 0, 1001, 200]}
        second.save()
        sel = RagSelection(lambda k: True, [], [])
        doc = second.document
        chunk = next(c for c in self.drawing_index[doc.kb.slug, doc.original_name, doc.pk] if '42 mm' in c['text'])
        row = dict(chunk, doc_id=str(doc.pk), source=doc.original_name)
        ids = [r['candidate_id'] for r in json.loads(sel.discover([row], [doc.kb.slug]))['candidates']]
        sel.read(ids)
        sel.select(ids)
        citation, = sel.citations
        page = citation['source_focus']
        ref = next(f for f in page['fields'] if '42 mm' in f['label'])
        self.assertEqual(ref['id'], f'd.{second.pk}.dimensions.0')
        data = self.client.get(reverse('kb:source_focus', args=[doc.pk]),
                               {'target': ref['id'], 'v': page['version']}).json()
        self.assertEqual(data['source_pages'], [1])
        self.assertEqual(data['blocks'], [])
