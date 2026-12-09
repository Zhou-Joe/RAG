"""Record extraction should find, read and cite evidence without preloading the attachments."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from kb.document_search import index_if_missing
from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.pdf_reports import Line
from kb.tracker import run_extraction
from kb.tracker_record_pages import RecordPages, VISION
from kb.tracker_record_research import INPUT_BYTES, Research, SYSTEM
from kb.tracker_record_search import Hit, RecordSearch
from kb.tracker_record_sources import RecordSources
from kb.tracker_reference_config import save
from kb.tracker_sheets import NO_LIMIT


class RecordResearchTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root,MEDIA_ROOT=root))
        self.owner = get_user_model().objects.create_user("record-researcher")
        def kb(slug):
            return KnowledgeBase.objects.create(slug=slug,name=slug,visibility="individual",created_by=self.owner)
        self.kb,self.other = kb("reports"),kb("reference")
        self.tr = KbTracker.objects.create(kb=self.kb,enabled=True,fields=[{"label":"Level"}])
        self.item = TrackerItem.objects.create(tracker=self.tr,name="Pump A")
        self.one = self.doc(self.kb,"report.txt","Code P27\nPrevious reading 7",tracker_item=self.item)
        self.two = self.doc(self.kb,"note.txt","Unrelated note from the same record",tracker_item=self.item)
        self.loose = self.doc(self.kb,"unselected.txt","SECRET OUTSIDE THE ROW: P27")
        self.policy = self.doc(self.other,"policy.txt","P27 classification\nHigh")
        self.hidden = self.doc(self.other,"other-policy.txt","ANOTHER SECRET: P27")
        self.row = TrackerRow.objects.create(tracker=self.tr,item=self.item)

    def doc(self,kb,name,body,**kwargs):
        d = Document.objects.create(kb=kb,original_name=name,md_content=body,status="completed",
                                    file_type=kwargs.pop("file_type","txt"),**kwargs)
        index_if_missing(d.pk,"default")
        return d

    def configure(self,**config):
        self.tr = save(self.tr,self.owner,config)
        return self.tr

    def test_group_and_selected_external_doc_read_only_on_demand_with_neighbours(self):
        self.configure(documents=[str(self.policy.pk)],direct_documents=[str(self.policy.pk)])
        self.one.chunk_count = 1
        self.one.save(update_fields=["chunk_count"])
        self.loose.chunk_count = 1
        self.loose.save(update_fields=["chunk_count"])
        turns = []
        def model(system,data,**kwargs):
            self.assertEqual(system,SYSTEM)
            self.assertNotIn("images",kwargs)
            self.assertEqual(kwargs["max_tokens"],NO_LIMIT)
            raw = json.dumps(data,ensure_ascii=False)
            self.assertLessEqual(len(raw.encode())+len(system.encode()),INPUT_BYTES)
            self.assertNotIn("SECRET",raw)
            step = len(turns)
            turns.append(raw)
            if step==0:
                for body in (self.one.md_content,self.two.md_content,self.policy.md_content,"P27"):
                    self.assertNotIn(body,raw)
                return {"calls":[{"source":"R","tool":"search","query":"Code"}]}
            if step==1:
                key = data["results"][-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"R","tool":"read","ids":[key]}]}
            if step==2:
                self.assertIn("Code P27",raw)
                return {"calls":[{"source":"D1","tool":"search","query":"P27"}]}
            if step==3:
                key = data["results"][-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"D1","tool":"neighbors","id":key,"direction":"next"}]}
            if step==4:
                key = data["results"][-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"D1","tool":"read","ids":[key]}]}
            eid = data["results"][-1]["result"][0]["id"]
            return {"done":True,"updates":[{"field":"Level","value":"High","evidence":[eid],"quotes":{eid:"High"}}]}
        with patch("kb.retriever.search_folder",return_value=[]) as retrieve, patch("kb.tracker_record_research.invoke",side_effect=model):
            self.assertTrue(run_extraction(self.one.pk))
        self.assertEqual(retrieve.call_args.kwargs["selected_documents"],{self.kb.slug:{self.one.original_name:str(self.one.pk)}})
        self.assertFalse(retrieve.call_args.kwargs["include_graph"])
        self.row.refresh_from_db()
        self.assertEqual(self.row.values,{"Level":"High"})
        self.assertEqual(self.row.field_sources["Level"][0]["doc_id"],str(self.policy.pk))

    def test_single_document_uses_same_tools_only_when_configured(self):
        doc = self.doc(self.kb,"single.txt","Sample P27")
        with patch("kb.tracker._llm_invoke",return_value='{"Level":"Local"}') as single, patch("kb.tracker_record_research.invoke") as tools:
            self.assertTrue(run_extraction(doc.pk))
            single.assert_called_once()
            tools.assert_not_called()
        tr = self.configure(documents=[str(self.policy.pk)])
        tr.rows.filter(document=doc).update(status="pending")
        with patch("kb.tracker._llm_invoke") as single, patch("kb.tracker_record_research.extract_record",return_value=({"Level":"Local"},{})) as tools:
            self.assertTrue(run_extraction(doc.pk))
            self.assertEqual(tools.call_args.args[2].pk,doc.pk)
            self.assertIsNone(tools.call_args.args[1].item_id)
            single.assert_not_called()

    def test_filters_and_aggregates_run_on_the_selected_table(self):
        tracker = KbTracker.objects.create(kb=self.other,enabled=True,fields=[{"label":"Asset"},{"label":"Amount"}])
        for code,amount in (("A",2),("A",5),("B",99)):
            TrackerRow.objects.create(tracker=tracker,status="done",values={"Asset":code,"Amount":amount})
        self.configure(trackers=[str(self.other.pk)])
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        result = r.tool({"source":"T1","tool":"query_tracker","filters":[{"field":"Asset","value":"A"}],
                         "metrics":[{"op":"sum","field":"Amount","as":"total"}]})
        self.assertEqual(float(result["result"]["groups"][0]["metrics"]["total"]),7)
        self.assertNotIn("rows",result["result"])
        with self.assertRaises(ValueError):
            r.tool({"source":"T1","tool":"search","query":"A"})
        with self.assertRaises(ValueError):
            r.tool({"source":"R","tool":"describe_table","dataset":"tracker"})

    def test_forged_or_revoked_hit_cannot_be_read_or_published(self):
        self.configure(documents=[str(self.policy.pk)])
        src = RecordSources(self.tr,self.row,self.one)
        r = Research(src,self.one)
        cid = r.tool({"source":"D1","tool":"search","query":"P27"})["candidates"][0]["id"]
        for bad in ({"source":"R","tool":"read","ids":[cid]},
                    {"source":"D1","tool":"neighbors","id":"made-up","direction":"next"},
                    {"source":"R","tool":"search","query":"P27","document":str(self.hidden.pk)}):
            try:
                result = r.tool(bad)
            except ValueError:
                continue
            self.assertEqual(result,{"candidates":[]})
        Document.objects.filter(pk=self.policy.pk).update(status="disabled")
        with self.assertRaises(ValueError): r.tool({"source":"D1","tool":"read","ids":[cid]})
        with self.assertRaises(ValueError): src.check()

    def test_vision_is_separate_and_a_partial_negative_cannot_fill_a_field(self):
        tr = self.configure(pdf_images=True)
        pdf = self.doc(self.kb,"signed.pdf","closing paragraph",file_type="pdf",file="signed.pdf")
        row = TrackerRow.objects.create(tracker=tr,document=pdf)
        r = Research(RecordSources(tr,row,pdf),pdf)
        r.field_rules = {"是否盖章":""}
        with patch("kb.tracker_record_pages.PdfPages") as pages, patch("kb.tracker_record_research.invoke") as vision:
            reader = pages.return_value.__enter__.return_value
            reader.__len__.return_value = 3
            reader.render.return_value = b"original pixels"
            pagespec = r.tool({"source":"R","tool":"search_pages","page":2,"query":"盖章"})
            self.assertFalse(pagespec["verified"])
            vision.assert_not_called()
            vision.return_value = {"pages":[{"page":2,"status":"not_visible","observation":"所查看的第二页未见印章"}]}
            e = r.tool({"source":"R","tool":"inspect_pages","query":"盖章","pages":[pagespec["candidates"][0]["id"]]})[0]
            self.assertEqual(vision.call_args.args[0],VISION)
            self.assertEqual([p for p,_ in vision.call_args.kwargs["images"]],[2])
            self.assertNotIn("pixels",str(e))
            self.assertEqual(r.accept([{"field":"是否盖章","value":"无","evidence":[e["id"]]}],[{"label":"是否盖章"}],{}),({},{}))
            with self.assertRaises(ValueError):
                r.tool({"source":"R","tool":"inspect_pages","query":"盖章","pages":["P999"]})
            r.pages.spent = 4
            with self.assertRaises(ValueError):
                r.tool({"source":"R","tool":"inspect_pages","query":"签名","pages":["P1"]})
        bound = RecordPages(RecordSearch(),True,report={"page":1,"end_page":2},shared=[2])
        with patch("kb.tracker_record_pages.PdfPages") as pages:
            pages.return_value.__enter__.return_value.__len__.return_value = 3
            self.assertEqual(bound.locate("R",r.sources.scopes["R"],{"page":2,"query":"印章"})["candidates"],[])

    def test_vector_hit_reads_only_immediate_chunks_of_the_same_file(self):
        from kb.keyword_index import add_chunks
        def index(doc,entries):
            add_chunks(doc.kb.slug,[SimpleNamespace(page_content=t,metadata={"source":doc.original_name}) for _,t in entries],
                       [k for k,_ in entries],strict=True)
        index(self.one,[("one-a","before"),("one-b","anchor"),("one-c","after")])
        index(self.loose,[("other-a","unrelated secret")])
        search = RecordSearch()
        hit = Hit("R",str(self.one.pk),self.one.original_name,self.kb.slug,"anchor",chunk="one-b")
        docs = Document.objects.filter(tracker_item=self.item)
        found = search.neighbours(hit,"both",docs)
        self.assertEqual([(x.chunk,x.text) for x in found],[("one-a","before"),("one-c","after")])
        self.assertEqual(search.neighbours(found[-1],"next",docs),[])
        self.doc(self.kb,self.one.original_name,"ambiguous filename")
        self.assertEqual(search.neighbours(hit,"both",docs),[])

    def test_combined_report_neighbour_cannot_jump_to_the_next_report(self):
        lines = [Line(0,1,"start A"),Line(1,1,"end A")]
        r = RecordSearch(report_lines=lines,local_doc=self.one.pk)
        docs = Document.objects.filter(pk=self.one.pk)
        result = r.find("R",docs,"end A")
        self.assertEqual(result[0].page,1)
        self.assertEqual(r.neighbours(result[0],"next",docs),[])
        self.assertEqual([h.text for h in r.neighbours(result[0],"prev",docs)],["start A"])

    def test_exhaustion_never_writes_a_partial_record_or_retries_with_full_ocr(self):
        def model(system,data,**kwargs):
            self.assertNotIn(self.one.md_content,str(data))
            return {"done":True,"updates":[{"field":"Level","value":"guessed","evidence":["bogus"]}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model), patch("kb.tracker._llm_invoke") as fallback:
            self.assertFalse(run_extraction(self.one.pk))
            fallback.assert_not_called()
        self.row.refresh_from_db()
        self.assertEqual((self.row.status,self.row.values),("failed",{}))
