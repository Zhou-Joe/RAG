"""A record carries its own full OCR and retrieves external passages and table data on demand."""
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
from kb.tracker_record_pages import VISION
from kb.tracker_record_research import NoConversation, Research, SYSTEM, extract_record, returned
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

    def test_full_local_documents_then_scoped_reference_passages_and_neighbours(self):
        self.configure(documents=[str(self.policy.pk)], direct_documents=[str(self.policy.pk)])
        Document.objects.filter(pk__in=[self.one.pk, self.policy.pk, self.hidden.pk]).update(chunk_count=1)
        requests, sessions = [], []

        def model(system, data, **kwargs):
            self.assertEqual(system, SYSTEM)
            self.assertNotIn("SECRET", str(data))
            self.assertNotIn("images", kwargs)
            self.assertTrue(kwargs["streamed"])
            if requests:
                self.assertEqual(data[:len(requests[-1])], requests[-1])
            requests.append(data)
            sessions.append(kwargs["session_id"])
            task = json.loads(data[0]["content"])
            self.assertEqual([(d["title"], d["ocr_text"]) for d in task["documents"]],
                             [(self.two.original_name, self.two.md_content), (self.one.original_name, self.one.md_content)])
            self.assertEqual({tool["function"]["name"] for tool in kwargs["tools"]}, {"save_record", "search"})
            if len(requests) == 1:
                self.assertNotIn(self.policy.md_content.splitlines()[0], str(data))
                self.assertEqual(task["state"]["required"], ["D1"])
                return {"calls":[{"source":"D1", "tool":"search", "query":"P27"}]}
            passage = returned(data)[-1]["result"]["passages"][0]
            if len(requests) == 2:
                self.assertIn("P27", passage["text"])
                return {"calls":[{"source":"D1", "tool":"search", "around":passage["id"], "direction":"next"}]}
            self.assertIn("High", passage["text"])
            return {"done":True, "updates":[{"field":"Level", "value":"High"}]}

        with patch("kb.retriever.search_folder", return_value=[]) as retrieve, patch("kb.tracker_record_research.invoke", side_effect=model):
            self.assertTrue(run_extraction(self.one.pk))
        self.assertEqual(len(set(sessions)), 1)
        self.assertEqual(retrieve.call_args.kwargs["selected_documents"], {self.other.slug:{self.policy.original_name:str(self.policy.pk)}})
        self.row.refresh_from_db()
        self.assertEqual(self.row.values, {"Level":"High"})
        self.assertEqual(self.row.field_sources, {})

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

    def test_system_endpoint_reuses_the_text_connection_for_search_then_save(self):
        from kb.models import SiteConfig
        from kb.tests.test_personal_services import inference_server

        self.configure(documents=[str(self.policy.pk)])
        def reply(payload):
            if any(m["role"] == "tool" for m in payload["messages"]):
                return "save_record", {"updates":[{"field":"Level", "value":"High"}]}
            return "search", {"source":"D1", "query":"P27"}

        with inference_server("site", keep_alive=True, tool_reply=reply) as site:
            cfg = SiteConfig.get()
            cfg.llm_base_url, cfg.llm_model = site.base + "/v1", "test-system-model"
            cfg.save()
            self.assertTrue(run_extraction(self.one.pk))
            self.assertEqual(len(site.calls), 2)
            self.assertTrue(site.session_ids[0])
            self.assertEqual(site.session_ids[0], site.session_ids[1])
            self.assertEqual(site.peers[0], site.peers[1])
            first, second = [call[2]["messages"] for call in site.calls]
            self.assertEqual(second[:len(first)], first)
        self.row.refresh_from_db()
        self.assertEqual((self.row.status, self.row.values, self.row.field_sources), ("done", {"Level":"High"}, {}))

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

    def test_forged_or_revoked_reference_cannot_be_read_or_published(self):
        self.configure(documents=[str(self.policy.pk)])
        src = RecordSources(self.tr, self.row, self.one)
        r = Research(src, self.one)
        eid = r.tool({"source":"D1", "tool":"search", "query":"P27"})["passages"][0]["id"]
        for call in ({"source":"R", "around":eid}, {"source":"D1", "around":"made-up"},
                     {"source":"D1", "query":"P27", "document":str(self.hidden.pk)}):
            with self.assertRaises(ValueError):
                r.tool({"tool":"search", **call})
        Document.objects.filter(pk=self.policy.pk).update(status="disabled")
        with self.assertRaises(ValueError):
            r.tool({"source":"D1", "tool":"search", "around":eid})
        with self.assertRaises(ValueError):
            src.check()

    def test_query_image_selects_up_to_four_originals_in_one_call_per_document(self):
        tr = self.configure(pdf_images=True)
        cases = ((1,[1]), (2,[1,2]), (3,[1,2,3]), (4,[1,2,3,4]), (5,[1,2,4,5]), (12,[1,2,11,12]))
        for count, _ in cases:
            self.doc(self.kb, f"{count}.pdf", "closing paragraph", file_type="pdf", file=f"{count}.pdf", tracker_item=self.item)
        r = Research(RecordSources(tr, self.row, self.one), self.one)
        with patch("kb.tracker_record_pages.PdfPages") as pages, patch("kb.tracker_record_research.invoke") as vision:
            reader = pages.return_value.__enter__.return_value
            reader.render.return_value = b"original pixels"
            def observe(system, data, **kwargs):
                self.assertEqual(system, VISION)
                self.assertEqual(kwargs["session_id"], r.image_session_id)
                self.assertNotEqual(kwargs["session_id"], r.session_id)
                self.assertEqual([page for page, _ in kwargs["images"]], data["pages"])
                return {"pages":[{"page":page, "status":"not_visible", "observation":"本页未见印章"} for page in data["pages"]]}
            vision.side_effect = observe
            for count, expected in cases:
                with self.subTest(pages=count):
                    vision.reset_mock()
                    reader.render.reset_mock()
                    reader.__len__.return_value = count
                    call = {"source":"R", "tool":"query_image", "document":f"{count}.pdf", "query":"印章"}
                    observations = r.tool(call)
                    self.assertEqual([obs["page"] for obs in observations], expected)
                    self.assertEqual([c.args[0] for c in reader.render.call_args_list], [p-1 for p in expected])
                    self.assertNotIn("pixels", str(observations))
                    vision.assert_called_once()
            explicit = r.tool({**call, "pages":[3]})
            self.assertEqual([e["page"] for e in explicit], [3])
            note = "抽查的四页均未见印章"
            self.assertEqual(r.accept([{"field":"是否盖章", "value":note}], [{"label":"是否盖章"}], {}),
                             ({"是否盖章": note}, {}))
            for invalid in ([1,2,3,4,5], [13], [0], ["P1"]):
                with self.assertRaises(ValueError):
                    r.tool({**call, "pages":invalid})

    def test_image_check_returns_to_same_text_session_and_saves_an_uncited_observation(self):
        self.configure(pdf_images=True)
        self.doc(self.kb, "approval.pdf", "", file_type="pdf", file="approval.pdf", tracker_item=self.item)
        text_sessions, image_sessions = [], []
        def model(system, data, **kwargs):
            if system == VISION:
                image_sessions.append(kwargs["session_id"])
                return {"pages":[{"page":1, "status":"visible", "observation":"红色印章"}]}
            text_sessions.append(kwargs["session_id"])
            if not returned(data):
                return [{"tool":"query_image", "source":"R", "document":"approval.pdf", "query":"是否盖章"}]
            self.assertEqual(returned(data)[0]["result"][0]["observation"], "红色印章")
            return [{"tool":"save_record", "updates":[{"field":"Level", "value":"已盖章"}]}]

        with patch("kb.tracker_record_pages.PdfPages") as pages, patch("kb.tracker_record_research.invoke", side_effect=model):
            reader = pages.return_value.__enter__.return_value
            reader.__len__.return_value = 1
            reader.render.return_value = b"pixels"
            self.assertTrue(run_extraction(self.one.pk))
        self.row.refresh_from_db()
        self.assertEqual((self.row.values, self.row.field_sources), ({"Level":"已盖章"}, {}))
        self.assertEqual(len(text_sessions), 2)
        self.assertEqual(text_sessions[0], text_sessions[1])
        self.assertEqual(len(image_sessions), 1)
        self.assertNotEqual(image_sessions[0], text_sessions[0])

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

    def test_query_image_excludes_other_reports_and_shared_pages(self):
        tr = self.configure(pdf_images=True)
        doc = self.doc(self.kb, "combined.pdf", "whole file", file_type="pdf", file="combined.pdf")
        row = TrackerRow.objects.create(tracker=tr, document=doc)
        r = Research(RecordSources(tr, row, doc), doc, report={"page":3,"end_page":9}, lines=[], shared_pages=[3,9])
        with patch("kb.tracker_record_pages.PdfPages") as pages, patch("kb.tracker_record_research.invoke") as vision:
            reader = pages.return_value.__enter__.return_value
            reader.__len__.return_value = 15
            reader.render.return_value = b"frame"
            expected = [4,5,7,8]
            vision.return_value = {"pages":[{"page":p, "status":"visible", "observation":"印章"} for p in expected]}
            args = {"tool":"query_image", "source":"R", "query":"印章"}
            self.assertEqual([e["page"] for e in r.tool(args)], expected)
            for forbidden in (2,3,9,10):
                with self.assertRaises(ValueError):
                    r.tool({**args, "pages":[forbidden]})
            vision.assert_called_once()

    def test_exhaustion_never_writes_a_partial_record_or_retries_with_full_ocr(self):
        def model(system,data,**kwargs):
            return {"done":True,"updates":[{"field":"Level","value":"draft"},{"field":"Unexpected","value":"x"}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model), patch("kb.tracker._llm_invoke") as fallback:
            self.assertFalse(run_extraction(self.one.pk))
            fallback.assert_not_called()
        self.row.refresh_from_db()
        self.assertEqual((self.row.status,self.row.values),("failed",{}))

    def test_retry_of_a_quote_failure_saves_generated_fields_in_one_call(self):
        TrackerRow.objects.filter(pk=self.row.pk).update(status="failed", error="文字引用必须是已读片段里的简短原文。")
        Document.objects.filter(pk=self.one.pk).update(md_content="采购金额 120 元")
        Document.objects.filter(pk=self.two.pk).update(md_content="运费 35 元")
        self.tr.fields = [{"label":"合计"}, {"label":"摘要"}]
        self.tr.save(update_fields=["fields"])
        answer = "本次采购含运费共计155元"

        def model(system, data, **options):
            docs = json.loads(data[0]["content"])["documents"]
            self.assertEqual({d["ocr_text"] for d in docs}, {"采购金额 120 元", "运费 35 元"})
            self.assertTrue(all("155" not in d["ocr_text"] and answer not in d["ocr_text"] for d in docs))
            save = next(t["function"] for t in options["tools"] if t["function"]["name"] == "save_record")
            item = save["parameters"]["properties"]["updates"]["items"]
            self.assertEqual(set(item["required"]), {"field", "value"})
            self.assertEqual(set(item["properties"]), {"field", "value", "document"})
            self.assertNotIn("evidence", system.lower() + str(data[0]).lower())
            self.assertNotIn("quote", str(item).lower())
            return [{"tool": "save_record", "updates": [{"field":"合计", "value":155}, {"field":"摘要", "value":answer}]}]
        with patch("kb.tracker_record_research.invoke", side_effect=model) as llm:
            self.assertTrue(run_extraction(self.one.pk))
        self.row.refresh_from_db()
        self.assertEqual((self.row.status, self.row.values, self.row.field_sources, self.row.error),
                         ("done", {"合计":"155", "摘要":answer}, {}, ""))
        llm.assert_called_once()

    def test_reducing_history_never_removes_or_repeats_local_attachments(self):
        r = Research(RecordSources(self.tr, self.row, self.one), self.one)
        opening = {"documents": r.attachments(), "fields": [{"label":"First"}]}
        second = {"fields":[{"label":"Second"}]}
        call = {"id":"call_1", "name":"search", "args":{"source":"D1", "query":"P27"}}
        result = ['{"passages":[{"id":"E3","text":"E3 text"}]}', '{"shortened":true,"ids":["E3"]}', False]
        r.tasks = [opening, second]
        r.log = [("task", json.dumps(opening)), ("round", [call], [result], {"required":[]}), ("task", json.dumps(second))]
        while r.shorten():
            self.assertEqual(json.loads(r.history()[0]["content"]), opening)
        self.assertEqual(len(r.history()), 2)
        self.assertEqual(r.plain_request()["documents"], opening["documents"])
        self.assertEqual(str(r.plain_request()).count(self.two.md_content), 1)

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
            if len(seen)==1:
                self.assertEqual(state["required"],["T1"])
                save = kwargs["tools"][0]["function"]["parameters"]["properties"]["updates"]["items"]
                self.assertEqual(set(save["properties"]), {"field", "value"})
                return {"done":True,"updates":[{"field":"Level","value":7}]}
            if len(seen)==2:
                self.assertIn("T1（query_tracker）", back[-1]["error"])
                return {"calls":[{"tool":"query_tracker","source":"T1","filters":[{"field":"Asset","value":"P27"}],
                                  "metrics":[{"op":"sum","field":"Amount","as":"total"}]}]}
            self.assertEqual(state["required"],[])
            self.assertEqual(back[-1]["result"]["result"]["groups"][0]["metrics"]["total"],7)
            return {"done":True,"updates":[{"field":"Level","value":7}]}
        with patch("kb.tracker_record_research.invoke",side_effect=model):
            values,refs = extract_record(self.tr,None,local,self.tr.fields,seed="pump A")
        self.assertEqual(values,{"Level":7})
        self.assertEqual(refs, {})

    def test_json_only_fallback_keeps_full_documents_and_reference_passages(self):
        self.configure(documents=[str(self.policy.pk)])
        seen = []
        def bounded(system, data, **kwargs):
            seen.append(data)
            if isinstance(data, list):
                if len(data) > 1:
                    raise NoConversation("assistant tool_calls are not supported")
                return {"calls": [{"tool":"search", "source":"D1", "query":"P27"}]}
            result = data["results"][0]["result"]["passages"][0]
            self.assertIn("P27", result["text"])
            self.assertEqual(data["documents"], json.loads(seen[0][0]["content"])["documents"])
            return {"done": True, "updates": [{"field":"Level", "value":"Calculated"}]}
        with patch("kb.tracker_record_research.bounded_invoke", side_effect=bounded):
            self.assertEqual(Research(RecordSources(self.tr,self.row,self.one), self.one).run(
                self.tr.fields, {}, name="Pump A", instruction="", seed=""), ({"Level":"Calculated"}, {}))
        self.assertEqual(len(seen), 3)

    def test_context_rejection_of_complete_attachments_is_terminal(self):
        import httpx
        from openai import BadRequestError
        req = httpx.Request("POST", "http://unused.invalid")
        err = BadRequestError("maximum context length exceeded", response=httpx.Response(400, request=req), body=None)
        with patch("kb.tracker_record_research.invoke", side_effect=err) as model:
            with self.assertRaisesRegex(ValueError, "完整附件"):
                extract_record(self.tr, self.row, self.one, self.tr.fields)
        model.assert_called_once()

    def test_table_schema_and_aggregate_use_one_registered_tool(self):
        KbTracker.objects.create(kb=self.other, enabled=True, fields=[{"label":"Asset"}, {"label":"Drawing Number"}])
        self.configure(trackers=[str(self.other.pk)])
        r = Research(RecordSources(self.tr, self.row, self.one), self.one)
        self.assertEqual(r.catalog["T1"]["table"]["fields"], ["Asset", "Drawing Number"])
        self.assertEqual([s["function"]["name"] for s in r.tools], ["save_record", "query_tracker"])
        schema = r.tool({"tool":"query_tracker", "source":"T1", "schema_only":True, "query":"Drawing"})
        self.assertEqual(schema["fields"], ["Drawing Number"])
        self.assertNotIn("T1", r.covered)
        r.tool({"tool":"query_tracker", "source":"T1", "filters":[{"field":"Drawing Number","value":"Pump A"}]})
        self.assertIn("T1", r.covered)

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

    def test_history_budget_uses_token_counts_returned_by_the_service(self):
        from kb.tracker_record_research import REQUEST_TOKENS, SHARE
        r = Research(RecordSources(self.tr, self.row, self.one), self.one)
        self.assertIsNone(r.room)
        r.measure(3000, 1000)
        self.assertEqual(r.room, int(SHARE * REQUEST_TOKENS * 3))

    def test_full_ocr_of_every_page_is_recovered_if_flat_text_is_missing(self):
        from kb.provenance import persist_content_list
        doc = self.doc(self.kb, "long.pdf", "", file_type="pdf", tracker_item=self.item)
        pages = [f"page {i+1} of the report" for i in range(10)]
        persist_content_list(doc.pk, [{"page_idx":i, "type":"text", "text":v} for i, v in enumerate(pages)])
        docs = Research(RecordSources(self.tr, self.row, self.one), self.one).attachments()
        self.assertEqual(next(d["ocr_text"] for d in docs if d["document"] == str(doc.pk)), "\n".join(pages))
        self.assertNotIn("SECRET", str(docs))

    def test_long_utf8_ocr_and_duplicate_titles_survive_multiple_field_batches(self):
        large = "长文" * 37000 + " FINAL-MARKER"
        other = self.doc(self.kb, self.one.original_name, large, tracker_item=self.item)
        turns = []
        def model(system, data, **kwargs):
            turns.append(data)
            task = json.loads(data[0]["content"])
            same = {d["document"]:d for d in task["documents"] if d["title"] == self.one.original_name}
            self.assertEqual(same[str(other.pk)]["ocr_text"], large)
            self.assertEqual(same[str(self.one.pk)]["ocr_text"], self.one.md_content)
            self.assertEqual(sum(m["content"].count("FINAL-MARKER") for m in data), 1)
            if len(turns) > 1:
                self.assertEqual(data[:len(turns[0])], turns[0])
            return {"done":True, "updates":[]}
        with patch("kb.tracker_record_research.invoke", side_effect=model):
            extract_record(self.tr, self.row, self.one, [{"label":str(i)} for i in range(6)])
        self.assertEqual(len(turns), 2)

    def test_a_long_research_shows_it_is_alive_and_its_result_is_still_saved(self):
        from datetime import timedelta
        from django.utils import timezone
        real, later, claimed = timezone.now, [timedelta(0)], []
        def model(system,data,**kwargs):
            claimed.append(TrackerRow.objects.get(pk=self.row.pk).updated_at)
            if len(claimed)==1:
                later[0] = timedelta(minutes=5)   # the next round begins five minutes on
                return {"done":True,"updates":[{"field":"missing field"}]}
            return {"done":True,"updates":[]}
        with patch("kb.tracker_record_sources.timezone",SimpleNamespace(now=lambda:real()+later[0])):
            with patch("kb.tracker_record_research.invoke",side_effect=model):
                self.assertTrue(run_extraction(self.one.pk))
        # The claim was refreshed for the page's count of twenty minutes, and the write that compares the row with
        # the claim still found it: the result is saved.
        self.assertGreater(claimed[1],claimed[0])
        self.row.refresh_from_db()
        self.assertEqual((self.row.status,self.row.values,self.row.error),("done",{"Level":""},""))

    def test_only_registered_tools_are_callable_and_instructions_are_complete(self):
        r = Research(RecordSources(self.tr, self.row, self.one), self.one)
        self.assertEqual([s["function"]["name"] for s in r.tools], ["save_record"])
        for name in ("list_files","read_page","read","neighbors","inspect_pages","search_pages","describe_table","rules","list_evidence","recall"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "未知登记工具"):
                r.tool({"source":"R", "tool":name})
        rules, hint = "登记范围" * 180, "字段要求" * 70
        with patch("kb.tracker_record_research.invoke", return_value={"done":True, "updates":[]}) as model:
            r.run([{"label":"Level", "hint":hint}], {}, name="Pump A", instruction=rules, seed="")
        task = json.loads(model.call_args.args[1][0]["content"])
        self.assertEqual((task["rules"], task["fields"][0]["hint"]), (rules, hint))

    def test_filenames_resolve_inside_the_selected_source_only(self):
        self.configure(documents=[str(self.policy.pk)])
        r = Research(RecordSources(self.tr,self.row,self.one),self.one)
        args = {"source":"D1", "tool":"search", "query":"P27"}
        expected = r.tool(args)
        self.assertTrue(expected["passages"])
        self.assertEqual(r.tool({**args, "document":self.policy.original_name}), expected)
        self.assertEqual(r.tool({**args, "document":str(self.policy.pk)}), expected)
        with self.assertRaisesRegex(ValueError, '"source": "D1"'):
            r.tool({**args, "source":self.policy.original_name})
        for wrong in (self.hidden.original_name, str(self.hidden.pk)):
            with self.assertRaises(ValueError):
                r.tool({**args, "document":wrong})

    def test_report_page_does_not_read_another_record_on_the_same_page(self):
        pdf = self.doc(self.kb,"combined.pdf","outside this report",file_type="pdf")
        row = TrackerRow.objects.create(tracker=self.tr, document=pdf)
        r = Research(RecordSources(self.tr,row,pdf),pdf,report={"page":1,"end_page":2},lines=[Line(0,2,"this report")])
        self.assertEqual([(d["title"], d["ocr_text"]) for d in r.attachments()], [("combined.pdf", "this report")])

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
