import json

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from kb.models import Document, KbTracker, KnowledgeBase, TableViewPreference, TrackerRow
from kb.original_documents import text_tables
from kb.tracker_sheet_grid import projection_grid


class OriginalTableTests(TestCase):
    def setUp(self):
        self.user=get_user_model().objects.create_user("table-viewer")
        self.peer=get_user_model().objects.create_user("table-peer")
        self.kb=KnowledgeBase.objects.create(slug="source-table",name="公开数据",is_folder=True)
        self.child=KnowledgeBase.objects.create(slug="source-file",name="报告",parent=self.kb)
        self.doc=Document.objects.create(kb=self.child,original_name="报告.pdf",status="completed",
            md_content="# 指标\n\n| 日期 | 数值 |\n|---|---|\n| 2026/12/02 | 12 |\n| 2026/12/01 | 2 |\n| 暂无 | 10 |")
        self.client.force_login(self.user)
        self.url=reverse("kb:kb_original_table", args=[self.kb.slug])
        self.doc_scope={"source":"documents","document":self.doc.pk}

    def test_document_table_sort_date_filter_personal_timestamp_and_revocation(self):
        table=self.client.get(self.url,{**self.doc_scope,"kind":"tables"}).json()["tables"][0]
        scope={**self.doc_scope,"table":table["key"]}
        data=self.client.get(self.url,{**scope,"sort":"1"}).json()
        self.assertEqual([r[1] for r in data["rows"]],["2","10","12"])
        self.assertTrue(self.client.post(self.url,{**scope,"kind":"timestamp","timestamp_field":"日期"}).json()["ok"])
        for user, expected in ((self.peer,""),(self.user,"日期")):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url,scope).json()["timestamp_field"],expected)
        one=self.client.get(self.url,{**scope,"from":"2026-12-01","to":"2026-12-01"}).json()
        self.assertEqual(one["rows"], [["2026/12/01","2"]])
        self.assertEqual(self.client.post(self.url,{**scope,"kind":"timestamp","timestamp_field":"不存在"}).status_code,400)
        self.doc.status=Document.Status.DISABLED
        self.doc.save(update_fields=["status","updated_at"])
        self.assertEqual(self.client.get(self.url,scope).status_code,404)
        self.assertEqual(self.client.post(self.url,{**scope,"kind":"timestamp","timestamp_field":"日期"}).status_code,404)

    def test_raw_tracker_sorts_before_pagination_and_hides_unselected_fields(self):
        self.kb.category="business";self.kb.active_fields=["数值","日期"];self.kb.save()
        tracker=KbTracker.objects.create(kb=self.kb,enabled=True,fields=[{"label":k} for k in ("日期","数值","秘密")])
        TrackerRow.objects.bulk_create([TrackerRow(tracker=tracker,status="done",external_id=f"digest:{n}",
            values={"日期":"2026-12-01","数值":str(n),"秘密":"RESTRICTED"}) for n in range(56)])
        scope={"source":"tracker:"+self.kb.slug}
        first=self.client.get(self.url,{**scope,"sort":"1","desc":"1"}).json()
        self.assertEqual(first["total"],56)
        self.assertEqual([first["rows"][0][1],first["rows"][-1][1]],["55","16"])
        self.assertNotIn("秘密",first["fields"])
        self.assertEqual(self.client.get(self.url,{**scope,"sort":"2"}).status_code,400)
        self.assertEqual(self.client.post(self.url,{**scope,"kind":"timestamp","timestamp_field":"秘密"}).status_code,400)
        self.assertEqual(self.client.get(self.url,self.doc_scope|{"kind":"tables"}).status_code,404)
        self.assertFalse(TableViewPreference.objects.exists())

    def test_worksheet_manifest_reads_only_selected_sheet_and_sorts_original_cells(self):
        self.doc.file_type = "xlsx"
        self.doc.md_content = json.dumps({"kind":"spreadsheet_rows", "sheets":[
            {"sheet":s, "columns":[{"field":"项目"},{"field":"数量"}]} for s in ("甲","乙")]}, ensure_ascii=False)
        self.doc.save()
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        for i, (sheet, value) in enumerate([("甲",10),("甲",2),("乙",500)]):
            TrackerRow.objects.create(document=self.doc, tracker=tracker, source_sheet=sheet, source_row=i+2,
                                      status="done", values={"项目":sheet,"数量":value})
        menu = self.client.get(self.url,self.doc_scope|{"kind":"tables"}).json()["tables"]
        self.assertEqual([t["title"] for t in menu],["甲","乙"])
        rows = self.client.get(self.url,self.doc_scope|{"table":menu[0]["key"],"sort":"1"}).json()["rows"]
        self.assertEqual(rows,[["甲",2],["甲",10]])

    def test_grouped_tracker_sorts_using_selected_day_and_metric_before_paging(self):
        tr = KbTracker.objects.create(kb=self.kb, enabled=True,
            fields=[{"label": name} for name in ("设备", "日期", "用量")])
        TrackerRow.objects.bulk_create([TrackerRow(tracker=tr, status="done",
            values={"设备":str(i),"日期":"周一","用量":i}) for i in range(55)])
        TrackerRow.objects.create(tracker=tr, status="done", values={"设备":"0","日期":"周二","用量":999})
        url = reverse("kb:tracker_layout", args=[self.kb.slug])
        params = {"kind": "projection", "project": "pivot", "axis": "设备", "across": "日期",
                  "metric": "用量", "reduce": "sum",
                  "header_sort": json.dumps({"metric": 0, "pivot": "周一"}), "header_desc": "1"}
        grid = self.client.get(url, params).json()
        self.assertEqual([grid["rows"][0]["cells"][0],grid["rows"][-1]["cells"][0]], ["54","5"])
        self.assertEqual(grid["total"],55)
        second = self.client.get(url, {**params, "page": "2"}).json()
        self.assertEqual([row["cells"][0] for row in second["rows"]], ["4", "3", "2", "1", "0"])

    def test_pivot_sorts_count_and_latest_in_blank_column_with_missing_cells_last(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        for device, day, reading in [
            ("A", None, "Old"), ("A", "", "Beta"), ("B", None, "Zulu"),
            ("A", "Tue", "Omega"), ("C", "Tue", "Alpha"),
        ]:
            tracker.rows.create(status="done", values={"device": device, "day": day, "reading": reading})
        fields = {"device": "text", "day": "text", "reading": "text"}
        view = {"rows": ["device"], "column": "day", "measures": [
            {"op": "count", "field": "", "label": "Count"},
            {"op": "last", "field": "reading", "label": "Latest"},
        ]}
        # SQLite forbids redefining aggregates while another result on the connection is open.
        cursor = self.enterContext(connection.cursor())
        cursor.execute("SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT 3")
        self.assertEqual(cursor.fetchone(), (1,))
        for metric, descending, expected in [
            (0, "0", ["B", "A", "C"]), (0, "1", ["A", "B", "C"]), (1, "1", ["B", "A", "C"]),
        ]:
            with self.subTest(metric=metric, descending=descending):
                grid = projection_grid(tracker.rows.all(), fields, view, {
                    "header_sort": json.dumps({"metric": metric, "pivot": None}), "header_desc": descending,
                })
                cells = [row["cells"] for row in grid["rows"]]
                self.assertEqual([row[0] for row in cells], expected)
                self.assertIn(["A", 2, "Beta", 1, "Omega"], cells)
                self.assertIn(["C", None, None, 1, "Alpha"], cells)

    def test_merged_headers_and_vector_spreadsheet_keep_original_business_labels(self):
        html="<table><tr><th rowspan=2>对象</th><th colspan=2>营业</th></tr><tr><th>开</th><th>关</th></tr><tr><td>A</td><td>8</td><td>20</td></tr></table>"
        table=next(text_tables(html,"pdf"))
        self.assertEqual(table.fields,["对象","营业 / 开","营业 / 关"])
        self.assertEqual(table.rows,[["A","8","20"]])
        sheet=next(text_tables("## Sheet1\n<table><tr><th>行号</th><th>A</th></tr><tr><td>1</td><td>设备</td></tr><tr><td>2</td><td>马达</td></tr></table>","xlsx"))
        self.assertEqual((sheet.fields,sheet.rows),(["行号","设备"],[["2","马达"]]))
