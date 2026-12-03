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
            output.append({"values":{"景点":name,"日期":day,"开门":opening,"游客":int(visitors)}, "quote":line})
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

    def test_preview_reads_selected_files_and_requires_original_evidence(self):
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
        sheet=self.populate()
        params={"action":"data","sheet":sheet["id"]}
        grid=self.client.get(self.url,params)
        self.assertEqual(grid.status_code,200,grid.content)
        self.assertEqual(grid.json()["grid"]["rows"][0]["cells"],["火车","08:00",10.0,"10:00",30.0])
        self.assertEqual(grid.json()["counts"],{"ready":2})
        detail=self.client.get(self.url,{**params,"detail":1,"field":"景点","q":"火车","sort":"游客","desc":"1"}).json()["grid"]
        self.assertEqual(detail["total"],2)
        self.assertEqual(detail["rows"][0]["cells"][-1],30)
        self.assertIn(self.ids[1],detail["rows"][0]["url"])
        query=TrackerQuery(lambda kb:True)
        preview=query.preview(self.kb.slug)
        self.assertEqual(preview["tables"][0]["designed_sheets"][0]["sheet_id"],sheet["id"])
        result=json.loads(query.call("lookup",kb_slug=self.kb.slug,sheet_id=sheet["id"],
            filters=[{"field":"景点","op":"eq","value":"火车"}],metrics=[{"field":"游客","op":"sum","as":"总客流"}]))
        self.assertEqual(result["total_matched"],2,result)
        self.assertEqual(result["groups"][0]["metrics"]["总客流"],40)
        self.assertEqual(query.evidence[0]["query"]["sheet_id"],sheet["id"])
        from kb.tracker_query import validate_snapshot
        self.assertTrue(validate_snapshot(query.evidence[0], self.user))
        self.assertEqual(query.lookup(kb_slug=self.kb.slug)["total_matched"],0)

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
        for route in ("kb:manage_detail","kb:tracker"):
            self.assertContains(self.client.get(reverse(route,args=[slug])), 'id="trackerDesigner"')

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
    def test_select_two_files_design_preview_apply_and_read_source_on_mobile(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        user=get_user_model().objects.create_user("designer-browser",is_staff=True)
        self.client.force_login(user)
        kb=KnowledgeBase.objects.create(name="移动日报",slug="mobile-designer")
        KbTracker.objects.create(kb=kb,enabled=True)
        add_doc(kb,"周一.txt","项目 船 2026-12-01 09:00 20\n项目 火车 2026-12-01 08:00 10")
        add_doc(kb,"周二.txt","项目 船 2026-12-02 10:00 30")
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
                root.locator("[data-new]").click()
                expect(root.locator("[data-files] input")).to_have_count(2)
                for check in root.locator("[data-files] input").all():check.check()
                root.locator("[data-instruction]").fill("按景点比较两期营业时间")
                root.locator("[data-suggest]").click()
                expect(root.locator("[data-preview-grid] thead tr")).to_have_count(2)
                expect(root.locator("[data-proof] li")).to_have_count(2)
                root.locator("[data-kind]").select_option("detail")
                expect(root.locator("[data-preview-grid] tbody tr")).to_have_count(2)
                root.locator("[data-kind]").select_option("pivot")
                root.locator("[data-apply]").click()
                expect(root.locator("[data-title]")).to_have_text("营业时间对照")
                from concurrent.futures import ThreadPoolExecutor
                from kb.tracker_sheet_ingestion import drain
                with ThreadPoolExecutor(max_workers=1) as worker:
                    worker.submit(drain).result(timeout=10)
                page.reload()
                expect(root.locator("[data-result] tbody tr")).to_have_count(2)
                root.locator("[data-detail]").click()
                expect(root.locator("[data-result] tbody tr")).to_have_count(3)
                root.locator("[data-search]").fill("火车")
                expect(root.locator("[data-result] tbody tr")).to_have_count(1)
                expect(root.locator("[data-result] a")).to_have_text("周一.txt")
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"),391)
            finally:
                browser.close()
