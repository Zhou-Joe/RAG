import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow
from kb.tracker_reference_config import MAX_SOURCES, normalize, replace_document, save
from kb.tracker_reference_queries import LibrarySource
from kb.tracker_reference_tools import DIRECT_CHARS, DIRECT_TOTAL, ReferenceSession, TOOLS
from kb.tracker_record_research import extract_record, returned


class ReferenceCombinationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("reference-editor")
        self.target = self.library("observations")
        self.tracker = KbTracker.objects.create(kb=self.target, enabled=True, fields=[{"label":"Result"}])
        self.assets, self.repairs, self.policy = [self.library(k) for k in ("assets","repairs","policy")]
        self.asset_table = KbTracker.objects.create(kb=self.assets, enabled=True, fields=[{"label":"Asset"},{"label":"Amount"}])
        self.repair_table = KbTracker.objects.create(kb=self.repairs, enabled=True, fields=[{"label":"Asset"}])
        self.manual = self.doc(self.policy,"classification.pdf","Use policy 27 for pump A.")

    def library(self, name):
        return KnowledgeBase.objects.create(slug=name,name=name,visibility="individual",created_by=self.owner)

    def doc(self, library, name, body="", **opts):
        return Document.objects.create(kb=library,original_name=name,md_content=body,
                                       **{"status":"completed","file_type":"pdf",**opts})

    def workbook(self, name, value, *, status="completed"):
        doc = self.doc(self.assets,name,"DO_NOT_PASS_THE_WORKBOOK",file_type="xlsx",spreadsheet_mode="rows",status=status)
        TrackerRow.objects.create(tracker=self.asset_table,document=doc,status="done",source_sheet="Inventory",source_row=2,
                                  values={"Asset":"A","Amount":value})
        return doc

    def test_editor_requires_each_purpose_including_optional_references_and_allows_pdf_alone(self):
        self.client.force_login(self.owner)
        url = reverse("kb:tracker_reference_options") + "?target=" + self.target.slug
        root, doc = str(self.assets.pk), str(self.manual.pk)
        notes = {f"library:{root}": "Match equipment", f"tracker:{root}": "Count repairs",
                 f"document:{doc}": "Check classification"}
        config = {"libraries": [root], "trackers": [root], "documents": [doc],
                  "optional_sources": [f"tracker:{root}"], "instruction": "A global rule", "pdf_images": True}

        def submit(raw, version=0):
            return self.client.post(url, {"config": raw, "version": version}, content_type="application/json")

        for handle in notes:
            with self.subTest(handle=handle):
                incomplete = {**notes, handle: "  \t "}
                response = submit({**config, "source_notes": incomplete})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "请填写每项参考资料的用途。")
        self.tracker.refresh_from_db()
        self.assertEqual(self.tracker.reference_version, 0)
        self.assertFalse(self.tracker.reference_links.exists())
        complete = {**config, "source_notes": notes, "auto_documents": [doc], "library_modes": {root: "auto"}}
        for field, value in (("auto_documents", []), ("library_modes", {}), ("table_documents", [doc])):
            with self.subTest(field=field):
                response = submit({**complete, field: value})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["error"], "请为每项参考资料选择查阅方式。")
        response = submit(complete)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["config"]["source_notes"], notes)
        self.assertNotIn("auto_documents", response.json()["config"])
        self.assertNotIn("library_modes", response.json()["config"])
        response = submit({"pdf_images": True}, response.json()["version"])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(self.tracker.reference_links.exists())

    def test_new_library_rejects_missing_reference_purpose_without_leaving_a_partial_library(self):
        self.client.force_login(self.owner)
        doc = str(self.manual.pk)
        config = {"documents": [doc], "table_documents": [doc]}
        form = {"name": "New records", "purpose": "records", "access_level": "individual",
                "tracker_references": json.dumps(config)}
        url = reverse("kb:manage_list")
        response = self.client.post(url, form, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["message"], "请填写每项参考资料的用途。")
        self.assertFalse(KnowledgeBase.objects.filter(name=form["name"]).exists())
        config["source_notes"] = {f"document:{doc}": "  Match parts  "}
        form["tracker_references"] = json.dumps(config)
        response = self.client.post(url, form, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, 200, response.content)
        saved = KbTracker.objects.get(kb__slug=response.json()["slug"]).reference_config
        self.assertEqual(saved["source_notes"], {f"document:{doc}": "Match parts"})
        self.assertEqual(saved["table_documents"], [doc])

    def test_mixed_references_join_and_new_workbooks_appear_without_resaving(self):
        asset, repairs, manual = map(str,(self.assets.pk,self.repairs.pk,self.manual.pk))
        config = {"libraries":[asset],"trackers":[repairs],"documents":[manual],"direct_documents":[manual],
                  "library_modes":{asset:"tables"},
                  "source_notes":{f"library:{asset}":"Match asset names",f"tracker:{repairs}":"Count repairs",
                                  f"document:{manual}":"Interpret the policy"}}
        tracker = save(self.tracker,self.owner,config)
        self.assertEqual(set(tracker.reference_links.values_list("library_id",flat=True)),
                         {self.assets.pk,self.repairs.pk,self.policy.pk})
        self.workbook("first.xlsx",4)
        self.workbook("hidden.xlsx",900,status="disabled")
        TrackerRow.objects.create(tracker=self.repair_table,status="done",values={"Asset":"A"})
        aggregate = {"tool":"query_tracker","source":"L1","worksheet":"Inventory",
                     "filters":[{"field":"Asset","value":"A"}],"metrics":[{"op":"sum","field":"Amount","as":"amount"}]}
        local = self.doc(self.target,"pump.txt","pump A",file_type="txt")
        def evaluate(expected):
            turns = []
            def model(system,data,**kwargs):
                self.assertNotIn("DO_NOT_PASS_THE_WORKBOOK",json.dumps(data))
                back = returned(data)
                turns.append(1)
                if len(turns)==1:
                    self.assertNotIn(self.manual.md_content, str(data))
                    task = json.loads(data[0]["content"])
                    self.assertEqual(task["sources"]["D1"]["use"],"Interpret the policy")
                    self.assertEqual(task["sources"]["L1"]["mode"],"tables")
                    return {"calls":[{"tool":"search","source":"D1","query":"pump A"}]}
                if len(turns)==2:
                    self.assertIn("policy 27", back[-1]["result"]["passages"][0]["text"])
                    return {"calls":[aggregate,
                                  {"tool":"query_tracker","source":"T1","filters":[{"field":"Asset","value":"A"}],
                                   "metrics":[{"op":"count"}]}]}
                agg,count = [n["result"] for n in back if n.get("tool")=="query_tracker"]
                self.assertEqual(agg["result"]["groups"][0]["metrics"]["amount"],expected)
                self.assertEqual(count["result"]["groups"][0]["metrics"]["count"],1)
                self.assertEqual(back[1]["worksheet"], "Inventory")
                return {"done":True,"updates":[{"field":"Result","value":expected}]}
            with patch("kb.tracker_record_research.invoke",side_effect=model):
                values,refs = extract_record(tracker,None,local,tracker.fields,seed="pump A")
            self.assertEqual(values["Result"],expected)
            self.assertEqual(refs, {})
        evaluate(4)
        self.workbook("second.xlsx",6)
        evaluate(10)

    def test_same_library_three_scopes_independent_and_not_limited_to_one_of_each_kind(self):
        files = [self.doc(self.assets,f"note-{n}.pdf","a") for n in range(8)]
        root = str(self.assets.pk)
        docs = [str(d.pk) for d in files]
        saved = save(self.tracker,self.owner,{"libraries":[root],"trackers":[root],"documents":docs,
                     "direct_documents":[docs[0]],"table_documents":[docs[1]],"optional_sources":[f"document:{docs[2]}"],
                     "source_notes":{f"library:{root}":"all files",f"tracker:{root}":"tracker rows"}})
        self.assertEqual(saved.reference_links.count(),1)
        self.client.force_login(self.owner)
        url = reverse("kb:tracker_reference_options")
        data = self.client.get(url,{"action":"settings","target":self.target.slug}).json()
        self.assertEqual(data["limits"]["sources"],MAX_SOURCES)
        self.assertIn(f"tracker:{root}",data["sources"])
        self.assertIn(f"library:{root}",data["sources"])
        self.assertTrue(data["sources"][f"document:{docs[0]}"]["direct_allowed"])
        replacement = self.doc(self.assets,"replacement.pdf","new")
        replace_document(files[0],replacement)
        saved.refresh_from_db()
        self.assertEqual(saved.reference_config["direct_documents"],[str(replacement.pk)])
        self.assertIn(str(replacement.pk),saved.reference_config["documents"])
        with self.assertRaises(ValueError):
            normalize({"libraries":[root],"documents":[f"00000000-0000-0000-0000-{i:012d}" for i in range(MAX_SOURCES)]})

    def test_doc_queries_have_no_sibling_rows_and_workbooks_cannot_be_injected(self):
        one=self.workbook("one.xlsx",11)
        self.workbook("two.xlsx",22)
        pool=LibrarySource(self.owner,self.target,self.assets)
        table=pool.table(one)
        result,_=table.lookup({"filters":[{"field":"Asset","value":"A"}],"columns":["Amount"]})
        self.assertEqual([r["values"] for r in result["rows"]],[{"Amount":11}])
        with self.assertRaises(ValueError): table.lookup({})
        with self.assertRaises(ValueError): pool.document(str(self.manual.pk))
        with self.assertRaises(ValueError): save(self.tracker,self.owner,{"documents":[str(one.pk)],"direct_documents":[str(one.pk)]})
        with self.assertRaises(ValueError): save(self.tracker,self.owner,{"libraries":[str(self.target.pk)]})

    def test_original_table_without_a_tracker_queries_all_matches_only(self):
        doc=self.doc(self.policy,"expenses.pdf","# Receipts\n|Asset|Amount|\n|---|---|\n|A|4|\n|A|6|\n|B|99|")
        pool=LibrarySource(self.owner,self.target,self.policy)
        search=pool.search({"query":"expenses"},mode="tables")
        self.assertNotIn("excerpt",search["documents"][0])
        table=pool.table(pool.document(search["documents"][0]["document"]))
        self.assertEqual(table.describe({})["fields"],["Asset","Amount"])
        result,_=table.lookup({"filters":[{"field":"Asset","value":"A"}],"metrics":[{"op":"sum","field":"Amount","as":"total"}]})
        self.assertEqual(result["total_matched"],2)
        self.assertEqual(result["groups"][0]["metrics"]["total"],10)
        with self.assertRaises(ValueError): table.lookup({"table":"not-in-this-document","metrics":[{"op":"count"}]})
        self.assertEqual(doc.pk,pool.document(str(doc.pk)).pk)

    def test_optional_reference_can_be_skipped_and_short_direct_document_needs_no_tool(self):
        pk, root = str(self.manual.pk), str(self.assets.pk)
        tracker=save(self.tracker,self.owner,{"documents":[pk],"direct_documents":[pk]})
        with patch("kb.tracker_reference_tools.invoke",side_effect=AssertionError("unexpected planner call")):
            self.assertEqual(ReferenceSession(tracker).collect({})[0]["result"]["text"],self.manual.md_content)
        tracker=save(tracker,self.owner,{"documents":[pk],"direct_documents":[pk],"libraries":[root],
                                         "optional_sources":[f"library:{root}"]})
        def planner(system,data):
            self.assertEqual(data["still_required"],[])
            self.assertEqual(data["results"][0]["result"]["text"],self.manual.md_content)
            return {"done":True}
        with patch("kb.tracker_reference_tools.invoke",side_effect=planner):
            self.assertEqual(len(ReferenceSession(tracker).collect({})),1)

    def test_long_direct_documents_share_a_bound_and_remain_searchable(self):
        docs=[self.doc(self.policy,f"{n}.pdf","start " + "a"*15000 + " key-42") for n in range(4)]
        ids=[str(d.pk) for d in docs]
        tracker=save(self.tracker,self.owner,{"documents":ids,"direct_documents":ids})
        def planner(system,data):
            if len(data["results"])==len(docs):
                first=[r["result"] for r in data["results"]]
                self.assertTrue(all(r["truncated"] and r["next"] and len(r["text"])<=DIRECT_CHARS for r in first))
                self.assertLessEqual(sum(len(r["text"]) for r in first),DIRECT_TOTAL)
                return {"calls":[{"source":"D2","tool":"read_document","query":"key-42"}]}
            self.assertIn("key-42",data["results"][-1]["result"]["text"])
            return {"done":True}
        with patch("kb.tracker_reference_tools.invoke",side_effect=planner):
            ReferenceSession(tracker).collect({})


    def test_dynamic_hits_are_reauthorized_and_do_not_include_other_libraries(self):
        note=self.doc(self.assets,"lookup.pdf","permitted marker")
        self.doc(self.repairs,"lookup.pdf","foreign marker")
        self.doc(self.assets,"lookup-disabled.pdf","disabled marker",status="disabled")
        tracker=save(self.tracker,self.owner,{"libraries":[str(self.assets.pk)],"library_modes":{str(self.assets.pk):"text"}})
        def model(system,data):
            if not data["navigation"]:
                return {"calls":[{"source":"L1","tool":"search_library","query":"lookup"}]}
            hits=data["navigation"]["L1"]["documents"]
            self.assertEqual([h["document"] for h in hits],[str(note.pk)])
            self.assertNotIn("query_tracker",data["sources"]["L1"]["tools"])
            Document.objects.filter(pk=note.pk).update(status="disabled")
            return {"calls":[{"source":"L1","tool":"read_document","document":str(note.pk),"query":"marker"}]}
        with patch("kb.tracker_reference_tools.invoke",side_effect=model), self.assertRaisesMessage(ValueError,"权限"):
            ReferenceSession(tracker).collect({})

    def test_only_table_schema_can_be_used_for_design_without_exposing_rows(self):
        self.workbook("assets.xlsx",371)
        saved=save(self.tracker,self.owner,{"libraries":[str(self.assets.pk)]})
        def model(system,data):
            if not data["results"]:
                return {"calls":[{"source":"L1","tool":"describe_table"}]}
            schema=data["results"][0]["result"]
            self.assertTrue(schema["schema_only"])
            self.assertEqual(set(schema["fields"]),{"Asset","Amount"})
            self.assertNotIn("rows",schema)
            return {"done":True}
        with patch("kb.tracker_reference_tools.invoke",side_effect=model):
            ReferenceSession(saved).collect({},design=True)
