import json
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse

from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow, TrackerSheet, TrackerSheetSource
from kb.tracker_query import TrackerQuery
from kb.tracker_sheet_ingestion import document_ready, run_next
from kb.tracker_sheets import definition


def park_spec(source="documents"):
    return {"name":"营业时间对照", "grain":"一个景点在某天的一个营业时段", "source":source,
            "fields":[{"label":"景点","type":"text"},{"label":"日期","type":"date"},{"label":"开门","type":"time","group":"营业时段"},
                      {"label":"游客","type":"number","group":"客流"}],
            "view":{"kind":"pivot","rows":["景点"],"column":"日期","measures":[
                {"field":"开门","op":"last","label":"开门"},{"field":"游客","op":"sum","label":"客流"}]}}


def extract_fixture(system, payload):
    if "definition" not in payload and "references" in payload:
        docs = payload["references"]
        rows = [{"source":doc["id"], **fixture_rows(doc["text"])[0]} for doc in docs]
        return {"definition":park_spec(), "examples":rows}
    return {"complete":True,"rows":fixture_rows(payload["body"])}


def fixture_rows(body):
    output = []
    for line in body.splitlines():
        if line.startswith("项目 "):
            _,name,day,opening,visitors=line.split()
            output.append({"values":{"景点":name,"日期":day,"开门":opening,"游客":int(visitors)}})
    return output


def add_doc(kb, name, body):
    return Document.objects.create(kb=kb,original_name=name,file_type="txt",status="completed",md_content=body)


class DesignedSheetTests(TestCase):
    def setUp(self):
        self.user=get_user_model().objects.create_user("designer",is_staff=True)
        self.client.force_login(self.user)
        self.kb=KnowledgeBase.objects.create(name="公园",slug="park-design",is_folder=True)
        self.child=KnowledgeBase.objects.create(name="文件",slug="park-file",parent=self.kb)
        self.tracker=KbTracker.objects.create(kb=self.kb,enabled=True)
        self.docs=[add_doc(self.child,"日报1.txt","项目 火车 2026-12-01 08:00 10\n项目 船 2026-12-01 09:00 20"),
                   add_doc(self.child,"日报2.txt","项目 火车 2026-12-02 10:00 30")]
        self.url=reverse("kb:tracker_sheets", args=[self.kb.slug])
        self.ids=[str(d.pk) for d in self.docs]

    def post(self,action,**kw):
        return self.client.post(self.url,{"action":action,**kw},content_type="application/json")

    def apply(self, **kw):
        result=self.post("apply",documents=self.ids,definition=park_spec(),**kw)
        self.assertEqual(result.status_code,200,result.content)
        return result.json()["sheet"]

    def populate(self):
        result=self.apply()
        with patch("kb.tracker_sheet_ingestion.invoke",side_effect=extract_fixture):
            self.assertTrue(run_next());self.assertTrue(run_next());self.assertFalse(run_next())
        return result

    def test_preview_accepts_values_from_selected_files_and_rejects_unknown_sources(self):
        other=add_doc(self.child,"忽略.txt","do not send this to the model")
        with patch("kb.tracker_sheets.invoke",side_effect=extract_fixture) as ai:
            r=self.post("suggest",source="documents",documents=self.ids,instruction="按景点对照日期")
        self.assertEqual(r.status_code,200,r.content)
        sent=ai.call_args.args[1]
        self.assertEqual([d["id"] for d in sent["references"]],self.ids)
        self.assertNotIn("do not send",str(sent))
        self.assertEqual(r.json()["grid"]["rows"][0]["cells"],["火车","08:00",10,"10:00",30])
        self.assertEqual(len(r.json()["examples"]),2)
        self.assertFalse(TrackerSheet.objects.exists())
        bad={"definition":park_spec(),"examples":[{"source":str(other.pk),"quote":"bogus","values":{}}]}
        with patch("kb.tracker_sheets.invoke",return_value=bad):
            self.assertEqual(self.post("suggest",source="documents",documents=self.ids).status_code,400)
        bad["examples"][0]["source"]=self.ids[0]
        with patch("kb.tracker_sheets.invoke",return_value=bad):
            self.assertEqual(self.post("suggest",source="documents",documents=self.ids).status_code,400)

    def test_many_rows_from_one_file_grid_database_filter_and_tool_snapshot(self):
        from kb.models import TrackerSheetEntry
        sheet=self.populate()
        TrackerSheetEntry.objects.filter(source__sheet_id=sheet["id"]).update(quote="PRIVATE-LEGACY-EXCERPT")
        params={"action":"data","sheet":sheet["id"]}
        grid=self.client.get(self.url,params)
        self.assertEqual(grid.status_code,200,grid.content)
        self.assertEqual(grid.json()["grid"]["rows"][0]["cells"],["火车","08:00",10.0,"10:00",30.0])
        self.assertEqual(grid.json()["counts"],{"ready":2})
        detail=self.client.get(self.url,{**params,"detail":1,"field":"景点","q":"火车","sort":"游客","desc":"1"}).json()["grid"]
        self.assertEqual(detail["total"],2)
        self.assertEqual(detail["rows"][0]["cells"][-1],30)
        self.assertIn(self.ids[1],detail["rows"][0]["url"])
        self.assertTrue(all("quote" not in row for row in detail["rows"]))
        self.assertNotIn("PRIVATE-LEGACY-EXCERPT", str(detail))
        query=TrackerQuery(lambda kb:True)
        preview=query.preview(self.kb.slug)
        self.assertEqual(preview["tables"][0]["current_sheet"]["sheet_id"],sheet["id"])
        self.assertEqual(preview["tables"][0]["completed_rows"], 3)
        self.assertEqual([preview["tables"][0][key] for key in ("data_from","data_to")], ["2026-12-01","2026-12-02"])
        result=json.loads(query.call("lookup",kb_slug=self.kb.slug,
            filters=[{"field":"景点","op":"eq","value":"火车"}],metrics=[{"field":"游客","op":"sum","as":"总客流"}]))
        self.assertEqual(result["total_matched"],2,result)
        self.assertEqual(result["groups"][0]["metrics"]["总客流"],40)
        self.assertEqual(query.evidence[0]["query"]["sheet_id"],sheet["id"])
        from kb.tracker_query import validate_snapshot
        self.assertTrue(validate_snapshot(query.evidence[0], self.user))
        self.assertEqual(query.lookup(kb_slug=self.kb.slug)["total_matched"],3)
        self.assertEqual(query.lookup(kb_slug=self.kb.slug, sheet_id=None)["total_matched"],0)

    def test_chat_uses_current_facts_for_lookup_charts_and_business_date_trends(self):
        from kb.prompt_context import CATALOG_START, CATALOG_END
        from kb.tests.test_memory_oneshot import prompt_data
        from kb.tests.test_prompt_catalog import agent_options
        from kb.tracker_query import validate_snapshot

        self.tracker.fields = [{"label":"旧字段"}]
        self.tracker.save()
        TrackerRow.objects.create(tracker=self.tracker, document=self.docs[0], status="done", values={"旧字段":"原始数据"})
        raw_query = TrackerQuery(lambda kb: True)
        raw_query.call("lookup", kb_slug=self.kb.slug)
        current = self.populate()
        self.assertTrue(validate_snapshot(raw_query.evidence[0], self.user))
        evidence = []
        opts = agent_options(self.user, evidence=evidence)
        catalog = prompt_data(opts["system_prompt"], CATALOG_START, CATALOG_END)["libraries"]
        active = next(k for k in catalog if k["kb_slug"] == self.kb.slug)["current_sheet"]
        self.assertEqual((active["name"], active["fields"]["游客"]), ("营业时间对照", "number"))
        tools = {fn.__name__: fn for fn in opts["tools"]}
        slug = self.kb.slug
        summary = json.loads(tools["tracker_analyze"](slug, operation="sum", measure="游客", group="景点",
                              date_from="2026-12-01", date_to="2026-12-01", output="preview"))["analysis"]
        self.assertEqual({g["by"]["景点"]: g["metrics"]["value"] for g in summary["groups"]}, {"船":20,"火车":10})
        trend = json.loads(tools["tracker_analyze"](slug, mode="trend", operation="sum", measure="游客",
                           date_from="2026-12-01", date_to="2026-12-02", object_field="景点",
                           object_values=["火车"], output="preview"))["analysis"]
        self.assertEqual([p["value"] for p in trend["series"][0]["points"]], [10,30])
        self.assertEqual(trend["date_field"], "日期")
        options = json.loads(tools["tracker_analyze"](slug, mode="options", object_field="景点"))["analysis"]
        self.assertIn("游客", options["numeric_fields"])
        visual = json.loads(tools["tracker_visualize"](slug, kind="table"))
        self.assertEqual(visual["columns"], ["景点","日期","开门","游客"])
        self.assertEqual(visual["matching_rows"], 3)
        lookup = json.loads(tools["tracker_lookup"](kb_slug=slug, metrics=[{"op":"count","as":"次数"}]))
        self.assertEqual(lookup["groups"][0]["metrics"]["次数"], 3)
        hours = json.loads(tools["tracker_lookup"](kb_slug=slug, metrics=[{"op":"min","field":"开门","as":"最早开门"},
                                                                          {"op":"max","field":"日期","as":"最后日期"}]))
        self.assertEqual(hours["groups"][0]["metrics"], {"最早开门":"08:00","最后日期":"2026-12-02"})

        next_spec = park_spec()
        next_spec["name"] = "新版景点表"
        newer = self.post("apply", documents=self.ids, definition=next_spec).json()["sheet"]
        query = TrackerQuery(lambda kb: True)
        waiting = query.lookup(kb_slug=slug)
        self.assertEqual(waiting["applied_query"]["sheet_id"], newer["id"])
        self.assertFalse(waiting["all_files_ready"])
        self.assertEqual(waiting["total_matched"], 0)
        self.assertEqual(query.lookup(kb_slug=slug, sheet_id=current["id"])["total_matched"], 3)
        self.assertTrue(evidence)
        for snapshot in evidence:
            self.assertTrue(validate_snapshot(snapshot, self.user), snapshot["source"])
        later = add_doc(self.child, "之后的日报.txt", "项目 船 2026-12-03 08:00 12")
        document_ready(later)
        self.assertEqual(set(later.designed_sources.values_list("sheet_id", flat=True)), {current["id"], newer["id"]})
        self.assertEqual(self.post("remove", sheet=newer["id"], revision=1).status_code, 200)
        self.assertEqual(query.lookup(kb_slug=slug)["applied_query"]["sheet_id"], current["id"])

    def test_analysis_respects_explicit_archives_and_does_not_fall_back(self):
        original = self.populate()["id"]
        self.tracker.fields = [{"label":"原始名称"}]
        self.tracker.save(update_fields=["fields"])
        for doc in self.docs:
            self.tracker.rows.create(document=doc, status="done", values={"原始名称":doc.original_name})
        url = reverse("kb:kb_analysis_data", args=[self.kb.slug])
        params = {"kind":"summary", "op":"count"}
        self.assertEqual(self.client.get(url, params).json()["sheet_id"], original)
        self.assertEqual(self.client.get(url, {**params, "source":"raw:" + self.kb.slug}).json()["total_matched"], 2)
        self.apply()
        self.assertEqual(self.client.get(url, {**params, "source":f"sheet:{original}"}).json()["sheet_id"], original)
        for source in ("sheet:999999", "raw:wrong-library"):
            self.assertEqual(self.client.get(url, {**params, "source":source}).status_code, 404)

    def test_analysis_page_uses_current_design_for_filtering_export_and_pagination(self):
        from io import BytesIO
        from openpyxl import load_workbook
        from kb.models import TrackerSheetEntry
        sheet_id = self.populate()["id"]
        source = TrackerSheetSource.objects.filter(sheet_id=sheet_id).first()
        TrackerSheetEntry.objects.bulk_create([
            TrackerSheetEntry(source=source, position=i+5, values={"景点":f"X-{i:02d}","游客":1,"日期":"2026-12-02"})
            for i in range(53)])
        page = reverse("kb:kb_analysis", args=[self.kb.slug])
        url = reverse("kb:kb_analysis_data", args=[self.kb.slug])
        self.assertContains(self.client.get(page), "营业时间对照")
        summary = {"kind":"summary","group":"景点","op":"sum","measure":"游客"}
        first = self.client.get(url, summary).json()
        self.assertEqual((first["sheet_id"], first["total_groups"], len(first["groups"]), first["has_more"]),
                         (sheet_id, 55, 50, True))
        second = self.client.get(url, {**summary,"offset":first["next_offset"]}).json()
        self.assertEqual(len(second["groups"]), 5)
        filtered = {**summary, "analysis_filters":json.dumps([{"field":"景点","op":"eq","value":"火车"}]),
                    "from":"2026-12-01","to":"2026-12-01"}
        self.assertEqual(self.client.get(url, filtered).json()["groups"][0]["metrics"]["value"], 10)
        earliest = {"kind":"summary", "op":"min", "measure":"开门"}
        self.assertEqual(self.client.get(url, earliest).json()["groups"][0]["metrics"]["value"], "08:00")
        self.assertEqual(self.client.get(url, {"kind":"summary", "op":"distinct_count", "measure":"景点"})
                         .json()["groups"][0]["metrics"]["value"], 55)
        book = load_workbook(BytesIO(self.client.get(url, {**filtered, "export":"xlsx"}).content), read_only=True)
        try:
            self.assertEqual(list(book.worksheets[0].values)[1][:2], ("火车", 10))
        finally:
            book.close()
        self.kb.visibility = "individual"
        self.kb.created_by = self.user
        self.kb.save()
        self.client.force_login(get_user_model().objects.create_user("unrelated-analysis"))
        self.assertEqual(self.client.get(page).status_code, 404)
        self.assertEqual(self.client.get(url, {**summary,"export":"xlsx"}).status_code, 404)

    def test_archived_raw_updates_feed_a_record_design_and_hidden_fields_stay_private(self):
        self.tracker.fields = [{"label":"景点"},{"label":"备注"}]
        self.tracker.save()
        record = TrackerRow.objects.create(tracker=self.tracker, document=self.docs[0], status="done",
                                          values={"景点":"火车", "备注":"旧值"})
        def save(name, field):
            spec = {"source":"records","name":name,"grain":"一个景点","fields":[{"label":field}],"view":{"kind":"detail"}}
            return self.post("apply", definition=spec).json()["sheet"]
        first = save("景点一览", "景点")
        last = save("现场备注", "备注")
        record.values = {"景点":"船","备注":"更新值"}
        record.save()
        query = TrackerQuery(lambda kb: True)
        self.assertEqual(query.lookup(kb_slug=self.kb.slug)["rows"][0]["values"], {"备注":"更新值"})
        self.assertEqual(query.lookup(kb_slug=self.kb.slug, sheet_id=first["id"])["rows"][0]["values"], {"景点":"船"})
        archive = query.lookup(kb_slug=self.kb.slug, sheet_id=None)["rows"][0]["values"]
        self.assertEqual(archive, record.values)
        from kb.tests.test_prompt_catalog import agent_options
        scoped = agent_options(self.user, search_scope={"kb":self.kb.slug, "row":record.pk})
        read_record = next(fn for fn in scoped["tools"] if fn.__name__ == "read_record_fields")
        self.assertEqual(json.loads(read_record())["rows"][0]["values"], record.values)
        self.kb.category = "business"
        self.kb.active_fields = ["景点"]
        self.kb.save()
        self.assertEqual([s["id"] for s in self.client.get(self.url).json()["sheets"]], [first["id"]])
        self.assertEqual(query.lookup(kb_slug=self.kb.slug)["applied_query"]["sheet_id"], first["id"])
        with self.assertRaises(ValueError):
            query.lookup(kb_slug=self.kb.slug, sheet_id=last["id"])

    def test_folder_with_one_child_design_routes_to_it_and_pins_its_history(self):
        from kb.tracker_query import validate_snapshot
        child_tracker = KbTracker.objects.create(kb=self.child, enabled=True, fields=[{"label":"景点"}])
        spec = definition({"source":"records", "name":"子库景点", "grain":"一个景点",
                           "fields":[{"label":"景点"}], "view":{"kind":"detail"}}, ["景点"])
        sheet = TrackerSheet.objects.create(tracker=child_tracker, definition=spec)
        TrackerRow.objects.create(tracker=child_tracker, document=self.docs[0], status="done", values={"景点":"船"})
        service = TrackerQuery(lambda kb: True)
        result = json.loads(service.call("lookup", kb_slug=self.kb.slug))
        self.assertEqual(result["applied_query"]["sheet_id"], sheet.pk)
        sibling = KnowledgeBase.objects.create(name="另一个子库", slug="other-park", parent=self.kb)
        KbTracker.objects.create(kb=sibling, enabled=True, fields=[{"label":"其他"}])
        with self.assertRaisesRegex(ValueError, "kb_slug"):
            service.lookup(kb_slug=self.kb.slug)
        self.assertTrue(validate_snapshot(service.evidence[0], self.user))
        with self.assertRaises(ValueError):
            TrackerQuery(lambda kb: kb != self.child).lookup(kb_slug=self.kb.slug, sheet_id=sheet.pk)

    def test_no_double_registration_revision_guard_and_late_file(self):
        saved=self.populate()
        third=add_doc(self.child,"次日.txt","项目 船 2026-12-03 08:15 45")
        document_ready(third);document_ready(third)
        self.assertEqual(TrackerSheetSource.objects.filter(document=third).count(),1)
        with patch("kb.tracker_sheet_ingestion.invoke",side_effect=extract_fixture):
            self.assertTrue(run_next());self.assertFalse(run_next())
        spec=park_spec()
        spec["view"]={"kind":"group","rows":["景点"],"column":"","measures":[{"op":"count","label":"天数"}]}
        updated=self.post("apply",sheet=saved["id"],revision=1,definition=spec,documents=[])
        self.assertEqual(updated.status_code,200,updated.content)
        self.assertFalse(run_next())
        self.assertEqual(self.post("apply",sheet=saved["id"],revision=1,definition=spec,documents=[]).status_code,409)
        result=self.client.get(self.url,{"action":"data","sheet":saved["id"]}).json()
        self.assertEqual(result["grid"]["rows"],[{"cells":["火车",2]},{"cells":["船",2]}])
        spec["grain"]="一个新项目"
        self.post("apply",sheet=saved["id"],revision=2,definition=spec,documents=[])
        self.assertEqual(TrackerSheetSource.objects.filter(status="pending").count(),3)
        self.assertEqual(self.client.get(self.url,{"action":"data","sheet":saved["id"]}).json()["grid"]["total"],0)
        progress=TrackerQuery(lambda k:True).lookup(kb_slug=self.kb.slug,sheet_id=saved["id"])
        self.assertFalse(progress["all_files_ready"])
        self.assertEqual(progress["source_files"]["pending"],3)

    def test_source_scope_read_only_users_and_structured_fields(self):
        other=get_user_model().objects.create_user("other")
        private=KnowledgeBase.objects.create(name="private",slug="other-private",visibility="individual",created_by=other)
        secret=add_doc(private,"secret","SECRET")
        self.assertEqual(self.post("suggest",source="documents",documents=[str(secret.pk)]).status_code,400)
        saved=self.populate()
        from django.db.models import Q
        with self.assertRaises(ValueError):
            TrackerQuery(lambda k:True,row_scope=Q(pk=12)).lookup(kb_slug=self.kb.slug,sheet_id=saved["id"])
        allowed=TrackerQuery(lambda k:k.pk==self.kb.pk)
        self.assertEqual(allowed.lookup(kb_slug=self.kb.slug,sheet_id=saved["id"])["total_matched"],0)
        self.kb.category="business";self.kb.active_fields=["景点"];self.kb.save()
        self.assertFalse(self.client.get(self.url).json()["sheets"])
        self.assertEqual(self.client.get(self.url,{"action":"data","sheet":saved["id"]}).status_code,404)
        self.assertFalse(self.client.get(self.url,{"action":"files"}).json()["files"])
        self.tracker.fields=[{"label":"景点"},{"label":"私密"}];self.tracker.save()
        TrackerRow.objects.create(tracker=self.tracker,status="done",values={"景点":"船","私密":"restricted"})
        spec={"source":"records","name":"现有项目","grain":"每个景点","fields":[{"label":"景点"}],"view":{"kind":"detail"}}
        with patch("kb.tracker_sheets.invoke",return_value={"definition":spec}) as ai:
            self.assertEqual(self.post("suggest",source="records").status_code,200)
        self.assertNotIn("restricted",str(ai.call_args))
        record_sheet=self.post("apply",definition=spec).json()["sheet"]
        self.assertEqual(self.client.get(self.url,{"action":"data","sheet":record_sheet["id"]}).json()["grid"]["rows"][0]["cells"],["船"])
        from kb import access
        with patch.object(access,"can_manage_kb",return_value=False):
            self.assertEqual(self.post("apply",definition=spec).status_code,403)
            self.assertEqual(self.client.get(self.url,{"action":"data","sheet":record_sheet["id"]}).status_code,200)

    def test_table_import_uses_true_cells_and_can_copy_a_complete_workbook_without_llm(self):
        doc=self.docs[0];doc.file_type="xlsx";doc.spreadsheet_mode="rows";doc.md_content='{"kind":"spreadsheet_rows"}';doc.save()
        for i in range(120):
            TrackerRow.objects.create(tracker=self.tracker,document=doc,source_sheet="日报",source_row=i+2,status="done",
                                      values={"地点":f"景点{i}","人数":i})
        spec={"source":"documents","name":"游客表","grain":"一个景点","fields":[{"label":"景点","column":"地点"},
              {"label":"游客","type":"number","column":"人数"}],"view":{"kind":"detail"}}
        with patch("kb.tracker_sheets.invoke",return_value={"definition":spec,"examples":[]}) as ai:
            r=self.post("suggest",source="documents",documents=[str(doc.pk)])
        self.assertEqual(r.status_code,200,r.content)
        self.assertIn("景点0",str(ai.call_args));self.assertNotIn("spreadsheet_rows",str(ai.call_args))
        saved=self.post("apply",documents=[str(doc.pk)],definition=spec).json()["sheet"]
        with patch("kb.tracker_sheet_ingestion.invoke",side_effect=AssertionError("unnecessary inference")):
            self.assertTrue(run_next())
        data=self.client.get(self.url,{"action":"data","sheet":saved["id"],"page":3}).json()["grid"]
        self.assertEqual(data["total"],120);self.assertEqual(len(data["rows"]),20)

    def test_initially_empty_record_library_has_working_designer(self):
        created=self.client.post(reverse("kb:manage_list"),{"purpose":"records","name":"空白","access_level":"individual"},
                                 HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(created.status_code,200,created.content)
        slug=created.json()["slug"]
        self.assertTrue(KbTracker.objects.get(kb__slug=slug).enabled)
        home = self.client.get(reverse("kb:manage_detail", args=[slug]))
        self.assertNotContains(home, 'id="trackerDesigner"')
        self.assertContains(home, reverse("kb:tracker", args=[slug]))
        self.assertContains(self.client.get(reverse("kb:tracker",args=[slug])), 'id="trackerDesigner"')

    def test_reference_selection_is_independent_of_data_scope_and_can_remove_a_design(self):
        third=add_doc(self.child,"目录内另一份.txt","原文保留")
        spec=park_spec()
        result=self.post("apply",definition=spec,documents=[self.ids[1]],auto=False,all_files=True).json()["sheet"]
        sheet=TrackerSheet.objects.get(pk=result["id"])
        self.assertEqual(sheet.sources.count(),3)
        choice=self.client.get(self.url,{"action":"files","sheet":sheet.pk}).json()
        self.assertEqual([f["id"] for f in choice["selected"]],[self.ids[1]])
        later=add_doc(self.child,"之后的文件.txt","原文保留")
        document_ready(later)
        self.assertFalse(sheet.sources.filter(document=later).exists())
        self.assertEqual(self.post("remove",sheet=sheet.pk,revision=0).status_code,409)
        self.assertEqual(self.post("remove",sheet=sheet.pk,revision=1).status_code,200)
        self.assertTrue(Document.objects.filter(pk=third.pk).exists())
        self.assertFalse(TrackerSheetSource.objects.exists())

    def test_read_only_views_do_not_change_design_or_trigger_extraction(self):
        key = self.populate()["id"]
        sheet = TrackerSheet.objects.get(pk=key)
        params = {"sheet":key, "action":"data", "project":"group", "axis":"景点", "metric":"游客", "reduce":"sum"}
        with patch("kb.tracker_sheets.invoke") as infer:
            summary = self.client.get(self.url, params).json()["grid"]
            self.assertEqual(summary["total"], 2)
            self.assertEqual(next(r["cells"][1] for r in summary["rows"] if r["cells"][0]=="火车"), 40)
            pivot = self.client.get(self.url, {**params,"project":"pivot","across":"日期"}).json()["grid"]
            self.assertEqual(len(pivot["headers"]), 3)
            for bad in ({"axis":"未授权"}, {"reduce":"bad"}, {"project":"pivot","across":"景点"}):
                self.assertEqual(self.client.get(self.url, {**params, **bad}).status_code, 400)
            infer.assert_not_called()
        self.assertEqual(TrackerSheet.objects.get(pk=key).revision, sheet.revision)

    def test_large_cross_tab_and_numeric_range_use_all_rows(self):
        spec=park_spec("records")
        self.tracker.fields=[{"label":f["label"]} for f in spec["fields"]];self.tracker.save()
        rows=[TrackerRow(tracker=self.tracker,status="done",values={"景点":f"P{i:03}","日期":f"2026-12-{d:02}",
             "开门":"08:00","游客":i+d}) for i in range(110) for d in range(1,11)]
        TrackerRow.objects.bulk_create(rows)
        sheet=self.post("apply",definition=spec).json()["sheet"]
        params={"action":"data","sheet":sheet["id"]}
        grid=self.client.get(self.url,{**params,"page":3,"column_page":2}).json()["grid"]
        self.assertEqual((grid["total"],grid["pages"],grid["column_pages"]),(110,3,2))
        self.assertEqual(grid["rows"][0]["cells"],["P100","08:00",108.0,"08:00",109.0,"08:00",110.0])
        filtered=self.client.get(self.url,{**params,"detail":"1","field":"游客","op":"between","q":"118","end":"119"}).json()
        self.assertEqual(filtered["grid"]["total"],3)

    def test_failed_extraction_cannot_publish_partial_documents_and_retry_reads_the_tail(self):
        self.docs[0].md_content="项目 船 2026-12-01 09:00 20\n"+"资料说明\n"*1700+"项目 小火车 2026-12-02 10:00 33"
        self.docs[0].save()
        saved=self.post("apply",definition=park_spec(),documents=[self.ids[0]]).json()["sheet"]
        def interrupted(system, data):
            if "小火车" in data["body"]:
                raise RuntimeError("temporary service failure")
            return extract_fixture(system,data)
        with patch("kb.tracker_sheet_ingestion.invoke", side_effect=interrupted):
            self.assertTrue(run_next())
        source=TrackerSheetSource.objects.get(sheet_id=saved["id"])
        self.assertEqual(source.status,"failed");self.assertEqual(source.entries.count(),0)
        self.assertEqual(self.post("retry",sheet=saved["id"]).status_code,200)
        with patch("kb.tracker_sheet_ingestion.invoke",side_effect=extract_fixture):
            self.assertTrue(run_next())
        self.assertEqual(set(v["景点"] for v in source.entries.values_list("values",flat=True)),{"船","小火车"})


class DesignerBrowserTests(StaticLiveServerTestCase):
    def test_mobile_library_opens_documents_then_aggregates_its_current_table(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        user = get_user_model().objects.create_user("analytics-browser")
        self.client.force_login(user)
        kb = KnowledgeBase.objects.create(name="园区日报", slug="mobile-analysis", purpose="sharepoint",
                                          visibility="individual", created_by=user, is_folder=True)
        child = KnowledgeBase.objects.create(name="日报", slug="analysis-source", parent=kb)
        doc = add_doc(child, "日报.txt", "示例日报")
        tracker = KbTracker.objects.create(kb=kb, enabled=True)
        sheet = TrackerSheet.objects.create(tracker=tracker, definition=definition(park_spec(), []))
        source = TrackerSheetSource.objects.create(document=doc, sheet=sheet, status="ready")
        for i, (ride, visitors) in enumerate([("火车",10),("船",20),("火车",30)], 1):
            source.entries.create(position=i, values={"景点":ride,"游客":visitors,"日期":f"2024-04-0{i}", "开门":f"0{i}:00"})
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width":390,"height":844})
                page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME,"url":self.live_server_url,
                                          "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                calls, errors = [], []
                page.on("request", lambda req: calls.append(req.url))
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
                expect(page.locator("#docList")).to_contain_text("日报.txt")
                self.assertFalse(any("/analysis/data/" in path or "tracker-data/" in path for path in calls))
                page.get_by_role("link", name="数据分析", exact=True).click()
                expect(page.get_by_role("heading", name="数据分析", exact=True)).to_be_visible()
                body = page.locator("#feedKbSummaryBody")
                expect(body.locator("td").nth(1)).to_have_text("3")
                page.get_by_role("button", name="筛选与设置").click()
                page.locator("#feedKbSummaryGroup").select_option("景点")
                page.get_by_role("button", name="合计", exact=True).click()
                page.locator("#feedKbMeasure").select_option("游客")
                page.locator("#feedKbFilterField").select_option("景点")
                page.locator("#feedKbSearch").fill("火车")
                page.locator("#feedKbApply").click()
                expect(body.locator("tr")).to_have_count(1)
                expect(body.locator("td").nth(0)).to_have_text("火车")
                expect(body.locator("td").nth(1)).to_have_text("40")
                expect(page.locator("#feedKbExport")).to_be_enabled()
                page.locator("#feedKbAdvanced summary").click()
                page.get_by_role("button", name="最小值", exact=True).click()
                page.locator("#feedKbMeasure").select_option("开门")
                page.locator("#feedKbApply").click()
                expect(body.locator("td").nth(1)).to_have_text("01:00")
                page.get_by_role("button", name="去重计数", exact=True).click()
                page.locator("#feedKbMeasure").select_option("日期")
                page.locator("#feedKbApply").click()
                expect(body.locator("td").nth(1)).to_have_text("2")
                self.assertFalse(any("kind=rows" in path for path in calls))
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 391)
                self.assertEqual(errors, [])
            finally:
                browser.close()

    def test_select_two_files_design_preview_apply_and_read_source_on_mobile(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        user=get_user_model().objects.create_user("designer-browser",is_staff=True)
        self.client.force_login(user)
        kb=KnowledgeBase.objects.create(name="移动日报",slug="mobile-designer")
        tracker = KbTracker.objects.create(kb=kb,enabled=True,fields=[{"label":"景点"}])
        monday = add_doc(kb,"周一.txt","项目 船 2026-12-01 09:00 20\n项目 火车 2026-12-01 08:00 10")
        add_doc(kb,"周二.txt","项目 船 2026-12-02 10:00 30")
        raw = TrackerRow.objects.create(tracker=tracker, document=monday, status="done", values={"景点":"原始景点"})
        with (patch("kb.tracker_sheets.invoke",side_effect=extract_fixture),
              patch("kb.tracker_sheet_ingestion.invoke",side_effect=extract_fixture),patch("kb.ingestion.start"),
              sync_playwright() as p):
            browser=p.chromium.launch(**launch_options())
            try:
                page=browser.new_page(viewport={"width":390,"height":820})
                page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME,"url":self.live_server_url,
                                          "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(self.live_server_url+reverse("kb:tracker",args=[kb.slug]))
                root=page.locator("#trackerDesigner")
                bar = root.locator('[data-extraction-list] li')
                expect(bar).to_have_text(["景点"])
                settings_menu = root.locator(".tracker-manage summary")
                settings_button = root.locator('[data-tracker-settings]')
                settings_button.click()
                root.locator('[data-config-tab="views"]').click()
                root.locator("[data-new]").click()
                expect(root.locator("[data-files] input")).to_have_count(2)
                for check in root.locator("[data-files] input").all():check.check()
                root.locator("[data-instruction]").fill("按景点比较两期营业时间")
                root.locator("[data-suggest]").click()
                expect(root.locator("[data-preview-grid] thead tr")).to_have_count(2)
                expect(root.locator("[data-proof] li")).to_have_count(2)
                root.locator("[data-kind]").select_option("detail")
                expect(root.locator("[data-preview-grid] tbody tr")).to_have_count(2)
                preview = root.locator("[data-preview-grid]")
                expect(preview.locator("th[scope=col]")).to_have_count(4)
                expect(preview.locator("tbody tr").first.locator("th, td")).to_have_count(4)
                expect(preview.locator("tbody th a")).to_have_count(2)
                expect(preview).not_to_contain_text(".txt")
                root.locator("[data-kind]").select_option("pivot")
                root.locator("[data-apply]").click()
                expect(root.locator("[data-title]")).to_have_text("营业时间对照")
                # The first grid request reads the same rows the test worker is about to update.
                expect(root.locator("[data-state]")).to_be_visible()
                from concurrent.futures import ThreadPoolExecutor
                from kb.tracker_sheet_ingestion import drain
                with ThreadPoolExecutor(max_workers=1) as worker:
                    worker.submit(drain).result(timeout=10)
                page.reload()
                expect(root.locator("[data-result] tbody tr")).to_have_count(2)
                expect(page.locator(".tracker-view-picker:visible")).to_have_count(1)
                expect(root.locator("#sheetAdvancedFilters")).to_be_hidden()
                root.locator("[data-tracker-filter-toggle]").click()
                expect(root.locator("[data-filter]")).to_be_visible()
                root.locator("[data-tracker-filter-toggle]").click()
                settings_menu.click()
                expect(root.locator("#trkMonitorBtn")).to_be_visible()
                expect(root.locator("#trkBackfill")).to_be_visible()
                settings_button.click()
                expect(root.locator("#trackerFields")).to_be_focused()
                references = root.locator('[data-config-tab="references"]')
                references.click()
                expect(references).to_be_focused()
                expect(references).to_have_attribute('aria-selected', 'true')
                expect(root.locator("[data-ref-query]")).to_be_visible()
                expect(bar).to_have_text(["景点", "日期", "开门", "游客"])
                expect(root.locator("[data-extraction-bar]")).to_be_visible()
                root.locator('[data-config-close]').click()
                root.locator("[data-view-picker]").select_option("detail")
                expect(root.locator("[data-result] tbody tr")).to_have_count(3)
                root.locator("[data-search]").fill("火车")
                expect(root.locator("[data-result] tbody tr")).to_have_count(1)
                grid = root.locator("[data-result]")
                expect(grid.locator("th[scope=col]")).to_have_count(4)
                expect(grid.locator("tbody tr").locator("th, td")).to_have_count(4)
                expect(grid).not_to_contain_text("周一.txt")
                source = grid.get_by_role("link", name="火车 · 查看原文 · 周一.txt")
                expect(source).to_have_text("火车")
                path = reverse("kb:document_html", args=[monday.pk])
                expect(source).to_have_attribute("href", path)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"),391)
                source.click()
                expect(page).to_have_url(self.live_server_url + path)

                spec = {"source":"records","name":"当前景点名录","grain":"一条景点记录",
                        "fields":[{"label":"景点"}],"view":{"kind":"detail"}}
                endpoint = reverse("kb:tracker_sheets", args=[kb.slug])
                csrf = next(c["value"] for c in page.context.cookies() if c["name"] == settings.CSRF_COOKIE_NAME)
                saved = page.request.post(self.live_server_url + endpoint, data={"action":"apply","definition":spec},
                                          headers={"X-CSRFToken": csrf})
                self.assertEqual(saved.status, 200)
                page.evaluate("(url) => localStorage.setItem('tracker-sheet:' + url, 'raw')", endpoint)
                tracker_url = self.live_server_url + reverse("kb:tracker", args=[kb.slug])
                page.goto(tracker_url)
                expect(root.locator("[data-title]")).to_have_text("当前景点名录")
                archive = root.locator("[data-archive]")
                expect(archive.locator("[data-archive-list]")).not_to_be_visible()
                archive.locator("summary").click()
                archive.get_by_role("button", name="营业时间对照").click()
                expect(root.locator("[data-title]")).to_have_text("营业时间对照")
                archive.locator("summary").click()
                archive.get_by_role("button", name="原始记录").click()
                expect(page.locator(f"#record-{raw.pk}")).to_be_visible()
                expect(bar).to_have_text(["景点"])
                expect(page.locator(".tracker-view-picker:visible")).to_have_count(1)
                settings_menu.click()
                expect(root.locator("#trkMonitorBtn")).to_be_visible()
                settings_menu.press("Escape")
                expect(root.locator("#trkMonitorBtn")).to_be_hidden()
                archive.locator("summary").click()
                root.locator("[data-tabs]").get_by_role("button", name="当前景点名录").click()
                expect(page.locator(f"#record-{raw.pk}")).not_to_be_visible()
                page.goto(tracker_url + f"?record={raw.pk}")
                expect(page.locator(f"#record-detail-{raw.pk}")).to_be_visible()
                page.goto(tracker_url)
                expect(root.locator("[data-title]")).to_have_text("当前景点名录")
            finally:
                browser.close()
