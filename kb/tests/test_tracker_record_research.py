"""Record extraction gives the start of every document up front, then finds, reads and cites evidence for the rest."""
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
from kb.tracker_record_research import INPUT_BYTES, NoConversation, Research, SYSTEM, TooLong, extract_record, returned
from kb.tracker_record_search import Hit, RecordSearch
from kb.tracker_record_sources import RecordSources
from kb.tracker_reference_config import save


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

    def test_group_and_selected_external_doc_are_given_up_front_then_read_with_neighbours(self):
        self.configure(documents=[str(self.policy.pk)],direct_documents=[str(self.policy.pk)])
        self.one.chunk_count = 1
        self.one.save(update_fields=["chunk_count"])
        self.loose.chunk_count = 1
        self.loose.save(update_fields=["chunk_count"])
        turns = []
        def model(system,data,**kwargs):
            self.assertEqual(system,SYSTEM)
            back = returned(data)
            self.assertNotIn("images",kwargs)
            self.assertNotIn("max_tokens",kwargs)   # the tracker's output limit, as invoke sets it by default
            self.assertTrue(kwargs["streamed"])
            raw = json.dumps(data,ensure_ascii=False)
            self.assertLessEqual(len(raw.encode())+len(system.encode()),INPUT_BYTES)
            self.assertNotIn("SECRET",raw)
            step = len(turns)
            if turns:
                previous = json.loads(turns[-1])
                self.assertEqual(data[:len(previous)],previous)  # include the actual state and the clock of that turn
            self.assertIn("server_clock",json.loads(data[-1]["content"])["state"])
            turns.append(raw)
            if step==0:
                # Every document of the record and every selected one is given up front, each with its evidence ID.
                self.assertEqual(json.loads(data[0]["content"])["given"],
                                 [{"id":"E1","source":"R","name":"note.txt","text":self.two.md_content},
                                  {"id":"E2","source":"R","name":"report.txt","text":self.one.md_content},
                                  {"id":"E3","source":"D1","name":"policy.txt","text":self.policy.md_content}])
                self.assertNotIn("SECRET",raw)
                return {"calls":[{"source":"R","tool":"search","query":"Code"}]}
            if step==1:
                self.assertEqual([m["role"] for m in data],["user","assistant","tool","user"])
                key = back[-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"R","tool":"read","ids":[key]}]}
            if step==2:
                self.assertIn("Code P27",raw)
                return {"calls":[{"source":"D1","tool":"search","query":"P27"}]}
            if step==3:
                self.assertEqual(len(back),3)   # every earlier round is still in the conversation
                key = back[-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"D1","tool":"neighbors","id":key,"direction":"next"}]}
            if step==4:
                key = back[-1]["result"]["candidates"][0]["id"]
                return {"calls":[{"source":"D1","tool":"read","ids":[key]}]}
            eid = back[-1]["result"][0]["id"]
            self.assertEqual([m["role"] for m in data][-3:],["assistant","tool","user"])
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
            return {"done":True,"updates":[{"field":"Level","value":"guessed","evidence":["bogus"]}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model), patch("kb.tracker._llm_invoke") as fallback:
            self.assertFalse(run_extraction(self.one.pk))
            fallback.assert_not_called()
        self.row.refresh_from_db()
        self.assertEqual((self.row.status,self.row.values),("failed",{}))

    def test_the_conversation_keeps_every_round_and_gives_up_the_oldest_returns_only_to_fit(self):
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        calls = [{"id":"call_1","name":"list_files","args":{"source":"R"}},{"id":"call_2","name":"list_files","args":{"source":"R","offset":"x"}}]
        r.log = [("task","{}"),("round",calls,[['{"files":[{"id":"d1"}]}','{"shortened":true,"ids":["d1"]}',False],
                                                     ['{"error":"无效的 offset。"}',None,False]])]
        self.assertTrue(r.shorten())    # a return that issued identifiers gives way to them; an error has nothing to give up
        sent = []
        with patch("kb.tracker_record_research.bounded_invoke",side_effect=lambda system,data,**kwargs:sent.append(data)):
            r.ask({})
        self.assertEqual([m["role"] for m in sent[0]],["user","assistant","tool","tool","user"])
        self.assertEqual(sent[0][1]["tool_calls"],calls)
        self.assertEqual(json.loads(sent[0][2]["content"]),{"shortened":True,"ids":["d1"]})
        self.assertEqual(json.loads(sent[0][3]["content"]),{"error":"无效的 offset。"})
        self.assertEqual(returned(sent[0]),[{"tool":"list_files","source":"R","result":{"shortened":True,"ids":["d1"]}},
                                             {"tool":"list_files","source":"R","offset":"x","error":"无效的 offset。"}])

        # With every return reduced, the oldest round leaves the conversation; last, the documents given up front
        # keep their IDs and lose their text.
        self.assertTrue(r.shorten())
        self.assertEqual(r.history(),[{"role":"user","content":"{}"}])
        self.assertFalse(r.shorten())   # a task that carries no document text stays as it is
        r.tasks[:] = [{}]   # as fill keeps them: one task beside each request for fields
        given = [{"id":"E1","text":"page one"},{"id":"E2","text":"page two"}]
        r.log.append(("task",json.dumps({"fields":[{"label":"Level"}],"given":given})))
        r.tasks.append({"fields":[{"label":"Level"}],"given":given})
        self.assertTrue(r.shorten())
        self.assertEqual(r.tasks[-1],{"fields":[{"label":"Level"}],"given":[{"id":"E1"},{"id":"E2","text":"page two"}]})
        self.assertTrue(r.shorten())
        self.assertEqual((json.loads(r.log[-1][1]),r.tasks[-1])[0],{"fields":[{"label":"Level"}],"given":[{"id":"E1"},{"id":"E2"}]})
        self.assertFalse(r.shorten())
        # A recall gives way to the IDs it brought back; rules and errors have nothing to give up.
        r.evidence["E1"] = ("R",{"text":"page one"},{"reference":True})
        r.rules = ""
        state = {"required":[]}
        self.assertEqual(r.perform({"tool":"recall","ids":["E1"]},state,[{"label":"Level"}],{})[0][1:],
                         ['{"shortened": true, "ids": ["E1"]}',False])
        self.assertIsNone(r.perform({"tool":"rules","offset":0},state,[{"label":"Level"}],{})[0][1])

    def test_saving_before_a_required_table_was_read_says_how_to_read_it(self):
        table = KbTracker.objects.create(kb=self.other,enabled=True,fields=[{"label":"Asset"},{"label":"Amount"}])
        for code,amount in (("P27",3),("P27",4),("P28",100)):
            TrackerRow.objects.create(tracker=table,status="done",values={"Asset":code,"Amount":amount})
        self.configure(trackers=[str(self.other.pk)])
        local = self.doc(self.kb,"pump.txt","pump A",file_type="txt")
        seen = []
        def model(system,data,**kwargs):
            self.assertEqual(system,SYSTEM)
            state = json.loads(data[-1]["content"])["state"]
            seen.append(state)
            back = returned(data)
            how = 'T1（用 query_tracker：{"source": "T1", "filters": [{"field": "Asset", "op": "contains", "value": "<identifier of this record>"}]}）'
            if len(seen)==1:
                self.assertEqual(state["required"],["T1"])
                self.assertEqual(state["consult"],{"T1":{"tool":"query_tracker","fields":["Asset","Amount"],
                    "call":{"source":"T1","filters":[{"field":"Asset","op":"contains","value":"<identifier of this record>"}]}}})
                return {"done":True,"updates":[{"field":"Level","value":7,"evidence":["E1"]}]}
            if len(seen)==2:
                self.assertEqual(back[-1]["error"],"仍需实际查阅来源 "+how)
                return {"calls":[{"tool":"query_tracker","source":"T1","filters":[{"field":"Asset","value":"P27"}],
                                  "metrics":[{"op":"sum","field":"Amount","as":"total"}]}]}
            self.assertEqual(state["required"],[])
            self.assertEqual(back[-1]["result"]["result"]["groups"][0]["metrics"]["total"],7)
            return {"done":True,"updates":[{"field":"Level","value":7,"evidence":["E1",back[-1]["result"]["id"]],"quotes":{"E1":"pump A"}}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model):
            values,refs = extract_record(self.tr,None,local,self.tr.fields,seed="pump A")
        self.assertEqual(values,{"Level":7})
        self.assertEqual([r["kind"] for r in refs["Level"]],["passage","tracker"])

    def test_a_service_that_takes_no_conversation_gets_one_request_with_every_return(self):
        seen = []
        def bounded(system,data,**kwargs):
            seen.append(data)
            if isinstance(data,list):
                if len(data)>1: raise NoConversation("assistant tool_calls are not supported")
                return {"calls":[{"tool":"search","source":"R","query":"Code"}]}
            results = data["results"]
            if not any(n.get("tool")=="read" for n in results):
                return {"calls":[{"tool":"read","source":"R","ids":[results[0]["result"]["candidates"][0]["id"]]}]}
            return {"done":True,"updates":[]}
        with patch("kb.tracker_record_research.bounded_invoke",side_effect=bounded), patch("kb.retriever.search_folder",return_value=[]):
            self.assertEqual(Research(RecordSources(self.tr,self.row,self.one),self.one).run([{"label":"Level"}],{},name="Pump A",instruction="",seed=""),({},{}))
        self.assertEqual([m["role"] for m in seen[0]],["user"])
        self.assertEqual([m["role"] for m in seen[1]],["user","assistant","tool","user"])
        self.assertEqual(seen[2]["fields"][0]["label"],"Level")
        self.assertEqual([n["tool"] for n in seen[2]["results"]],["search"])
        self.assertEqual([n["tool"] for n in seen[3]["results"]],["search","read"])

    def test_a_request_the_service_calls_too_long_is_sent_again_with_less_room(self):
        rooms = []
        def bounded(system,data,**kwargs):
            rooms.append(kwargs["input_bytes"])
            if kwargs["input_bytes"]>8000: raise TooLong("maximum context length")
            return {"done":True,"updates":[]}
        with patch("kb.tracker_record_research.bounded_invoke",side_effect=bounded):
            values,_ = Research(RecordSources(self.tr,self.row,self.one),self.one).run([{"label":"Level"}],{},name="Pump A",instruction="",seed="pump A")
        self.assertEqual(values,{})
        # The first request goes by the bytes; each time the service calls one too long, the next gets half the room.
        self.assertEqual(rooms[0],INPUT_BYTES)
        self.assertEqual(rooms[1:],[max(6000,room//2) for room in rooms[:-1]])
        self.assertLessEqual(rooms[-1],8000)

    def test_table_fields_come_with_the_task_and_describing_is_cut_short(self):
        table = KbTracker.objects.create(kb=self.other,enabled=True,fields=[{"label":"Asset"},{"label":"Drawing Number"}])
        self.configure(trackers=[str(self.other.pk)])
        seen = []
        def model(system,data,**kwargs):
            self.assertEqual(system,SYSTEM)
            state = json.loads(data[-1]["content"])["state"]
            seen.append(state)
            if len(seen)==1:
                task = json.loads(data[0]["content"])
                # The schema is in the task, and the way to the rows is a filter on the field named for a number.
                self.assertEqual(task["sources"]["T1"]["table"],
                                 {"dataset":"tracker","fields_count":2,"fields":["Asset","Drawing Number"],
                                  "worksheets_count":0,"worksheets":[]})
                self.assertEqual(state["consult"]["T1"]["call"],
                                 {"source":"T1","filters":[{"field":"Drawing Number","op":"contains","value":"Pump A"}]})
                return {"calls":[{"tool":"describe_table","source":"T1","query":letter} for letter in "abcde"]}
            back = returned(data)
            errors = [n.get("error") for n in back if n.get("tool")=="describe_table"]
            self.assertEqual((len(errors),errors[:4],errors[4].startswith("describe_table 已用过多次"),"query_tracker" in errors[4]),
                             (5,[None]*4,True,True))
            return {"calls":[{"tool":"query_tracker","source":"T1","filters":[{"field":"Drawing Number","value":"Pump A"}]}]} \
                   if len(seen)==2 else {"done":True,"updates":[]}
        with patch("kb.tracker_record_research.invoke",side_effect=model):
            self.assertEqual(Research(RecordSources(self.tr,self.row,self.one),self.one).run([{"label":"Level"}],{},name="Pump A",instruction="",seed="pump A"),({},{}))

    def test_a_model_service_that_fails_on_its_own_side_is_asked_once_more(self):
        import httpx
        from openai import APIConnectionError
        calls = []
        def bounded(system,data,**kwargs):
            calls.append(1)
            if len(calls)==1: raise APIConnectionError(request=httpx.Request("POST","http://model/v1"))
            return {"done":True,"updates":[]}
        with patch("kb.tracker_record_research.bounded_invoke",side_effect=bounded), patch("kb.tracker_record_research.time.sleep") as pause:
            self.assertEqual(Research(RecordSources(self.tr,self.row,self.one),self.one).run([{"label":"Level"}],{},name="Pump A",instruction="",seed="pump A"),({},{}))
        self.assertEqual((len(calls),pause.call_count),(2,1))

    def test_the_room_is_what_the_service_counts_in_tokens(self):
        from kb.tracker_record_research import REQUEST_TOKENS, SHARE
        seen, sent = [], []
        def bounded(system,data,**kwargs):
            seen.append(kwargs["input_bytes"])
            sent.append(Research.size(system,data))
            kwargs["usage"].update(prompt_tokens=1000)   # the service counts a thousand tokens for what it was sent
            return {"calls":[{"tool":"list_files","source":"R"}]} if len(seen)==1 else {"done":True,"updates":[]}
        with patch("kb.tracker_record_research.bounded_invoke",side_effect=bounded):
            Research(RecordSources(self.tr,self.row,self.one),self.one).run([{"label":"Level"}],{},name="Pump A",instruction="",seed="pump A")
        # The first request goes by the bytes; once counted, the room is the bytes of the window's share at that ratio.
        self.assertEqual(seen,[INPUT_BYTES,int(SHARE*REQUEST_TOKENS*(sent[0]/1000))])

    def test_short_documents_are_given_whole_and_long_ones_by_their_first_pages(self):
        from kb.tracker_record_research import PRELOAD_PAGES
        long_doc = self.doc(self.kb,"long.pdf","irrelevant once pages are read",file_type="pdf",tracker_item=self.item)
        from kb.provenance import persist_content_list
        persist_content_list(long_doc.pk,[{"page_idx":i,"type":"text","text":f"page {i+1} of the long report"} for i in range(8)])
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        given = r.preload()
        # The first page of every document comes before the second of any; nothing after the fifth.
        self.assertEqual([(entry["name"],entry.get("page"),entry["text"]) for entry in given],
                         [("long.pdf",1,"page 1 of the long report"),("note.txt",None,self.two.md_content),
                          ("report.txt",None,self.one.md_content)]
                         +[("long.pdf",n,f"page {n} of the long report") for n in range(2,PRELOAD_PAGES+1)])
        self.assertEqual([entry["id"] for entry in given],[f"E{n}" for n in range(1,PRELOAD_PAGES+3)])
        self.assertEqual((given[0]["pages"],"pages" in given[1],given[0]["source"]), (8,False,"R"))
        self.assertEqual((given[0]["id"] in r.evidence,r.covered>= {"R"}),(True,True))
        self.assertNotIn("SECRET",json.dumps(given,ensure_ascii=False))   # nothing from outside the record

    def test_a_long_page_is_cut_and_said_to_continue(self):
        from kb.tracker_record_research import PAGE_CHARS
        self.doc(self.kb,"wide.txt","字"*(PAGE_CHARS+50),tracker_item=self.item)
        given = Research(RecordSources(self.tr,self.row,self.one),self.one).preload()
        cut = next(entry for entry in given if entry["name"]=="wide.txt")
        self.assertEqual((cut["text"],cut.get("more")),("字"*PAGE_CHARS,True))
        self.assertNotIn("more",next(entry for entry in given if entry["name"]=="report.txt"))

    def test_a_long_research_shows_it_is_alive_and_its_result_is_still_saved(self):
        from datetime import timedelta
        from django.utils import timezone
        real, later, claimed = timezone.now, [timedelta(0)], []
        def model(system,data,**kwargs):
            claimed.append(TrackerRow.objects.get(pk=self.row.pk).updated_at)
            if len(claimed)==1:
                later[0] = timedelta(minutes=5)   # the next round begins five minutes on
                return {"calls":[{"source":"R","tool":"list_files"}]}
            return {"done":True,"updates":[]}
        with patch("kb.tracker_record_sources.timezone",SimpleNamespace(now=lambda:real()+later[0])):
            with patch("kb.tracker_record_research.invoke",side_effect=model):
                self.assertTrue(run_extraction(self.one.pk))
        # The claim was refreshed for the page's count of twenty minutes, and the write that compares the row with
        # the claim still found it: the result is saved.
        self.assertGreater(claimed[1],claimed[0])
        self.row.refresh_from_db()
        self.assertEqual((self.row.status,self.row.values,self.row.error),("done",{"Level":""},""))

    def test_preview_budget_shared_across_files_and_remaining_pages_read_on_demand(self):
        from kb.provenance import persist_content_list
        policy = self.doc(self.other, "policy.pdf", "flat", file_type="pdf")
        self.configure(documents=[str(policy.pk)])
        blocks = [{"page_idx":i,"type":"text","text":("报价😀\n" * 800 if i==0 else f"条款 {i+1}")} for i in range(8)]
        persist_content_list(policy.pk, blocks)
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        with patch("kb.tracker_record_research.PRELOAD_BYTES", 400):
            given = r.preload()
        self.assertLessEqual(len(json.dumps(given,ensure_ascii=False).encode()),400)
        self.assertNotIn("条款 8",str(given))
        self.assertTrue(next(x for x in given if x["source"] == "D1")["more"])
        self.assertEqual(r.tool({"source":"D1","tool":"read_page","page":8})["text"],"条款 8")
        with patch("kb.tracker_record_research.PRELOAD_BYTES", 0), patch("kb.tracker_record_text.load_content_list") as load:
            self.assertEqual(Research(RecordSources(self.tr,self.row,self.one),self.one).preload(),[])
            load.assert_not_called()

    def test_filename_errors_show_scoped_example_and_never_expand_permissions(self):
        self.configure(documents=[str(self.policy.pk)])
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        self.assertTrue(r.tool({"source":"D1","tool":"search","query":"P27"})["candidates"])
        for call in ({"source":self.policy.original_name}, {"source":"D1","document":self.policy.original_name}):
            with self.assertRaises(ValueError) as err:
                r.tool({**call,"tool":"search","query":"P27"})
            self.assertIn('"source": "D1"',str(err.exception))
            self.assertIn('"query": "P27"',str(err.exception))
        with self.assertRaises(ValueError): r.tool({"source":"D1","tool":"search","document":str(self.hidden.pk),"query":"P27"})
        with self.assertRaisesRegex(ValueError, "list_files"):
            r.tool({"source":"R","tool":"search","document":self.loose.original_name,"query":"P27"})

    def test_report_page_does_not_read_another_record_on_the_same_page(self):
        pdf = self.doc(self.kb,"combined.pdf","outside this report",file_type="pdf")
        row = TrackerRow.objects.create(tracker=self.tr, document=pdf)
        r = Research(RecordSources(self.tr,row,pdf),pdf,report={"page":1,"end_page":2},lines=[Line(0,2,"this report")])
        self.assertEqual(r.tool({"source":"R","tool":"read_page","page":2})["text"],"this report")
        with self.assertRaises(ValueError): r.tool({"source":"R","tool":"read_page","page":1})

    def test_explicit_model_oom_stops_without_fallback_or_restart_replay(self):
        import httpx
        from openai import BadRequestError, InternalServerError
        from kb.tracker import recover_interrupted_rows
        from kb.tracker_model_errors import MEMORY_ERROR, memory_failure
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        request = httpx.Request("POST","http://unused.invalid")
        for cls, code in ((BadRequestError,400),(InternalServerError,500)):
            err=cls("CUDA out of memory", response=httpx.Response(code,request=request), body=None)
            with patch("kb.tracker_record_research.invoke",side_effect=err) as model, patch("kb.tracker_record_research.time.sleep") as pause:
                with self.assertRaises(cls): r.run(self.tr.fields,{},name="Pump A",instruction="",seed="")
                model.assert_called_once()
                pause.assert_not_called()
        self.assertFalse(memory_failure("the engine ended (no exit status), last log line: a read lends cache slots: its buffers need 3.67 GiB, 0.54 GiB is free"))
        with patch("kb.tracker_record_research.invoke",side_effect=err):
            self.assertFalse(run_extraction(self.one.pk))
        self.row.refresh_from_db()
        self.assertTrue(self.row.error.startswith(MEMORY_ERROR))
        recover_interrupted_rows()
        self.row.refresh_from_db()
        self.assertEqual(self.row.status,"failed")
