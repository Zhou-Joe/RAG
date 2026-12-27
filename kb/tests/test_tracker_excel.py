"""Exercise the actual tracker download, including spreadsheet, task and document rows."""
import json
from datetime import datetime
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from kb.models import Document, KbTracker, KnowledgeBase, KnowledgeFeed


def detail(label, *columns):
    return {"label": label, "type": "subtable", "fields": [
        {"label": name, "type": kind} for name, kind in columns]}


class TrackerExcelTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("tracker-owner")
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="工程", slug="projects", is_folder=True, category="business",
                                               visibility="individual", created_by=self.owner)
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, name="项目", mode="push", created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "项目编号"}, {"label": "项目名称"},
            detail("物料清单", ("料号", "number"), ("供应商", "text"), ("数量", "number")),
            detail("检验记录", ("检验日期", "date"), ("合格", "text"))])
        self.url = reverse("kb:tracker", args=[self.kb.slug])

    def publish(self, key, **values):
        return self.tracker.rows.create(feed=self.feed, external_id=key, status="done",
                                        values={"项目编号": key, "项目名称": "同名项目", **values})

    def download(self):
        response = self.client.get(self.url, {"xlsx": 1})
        self.assertEqual(response.status_code, 200, response.content[:300])
        book = load_workbook(BytesIO(response.content))
        self.addCleanup(book.close)
        return book

    @staticmethod
    def records(sheet):
        header, *rows = sheet.values
        return [dict(zip(header, row)) for row in rows]

    def test_local_time_identical_with_or_without_detail_sheets(self):
        from django.utils import timezone
        row = self.publish("TIMESTAMP")
        with timezone.override("Asia/Shanghai"):
            expected = timezone.localtime(row.updated_at).replace(tzinfo=None, second=0, microsecond=0)
            self.assertEqual(self.records(self.download().active)[0]["记录时间"], expected)
            self.tracker.fields = self.tracker.fields[:2]
            self.tracker.save()
            self.assertEqual(self.records(self.download().active)[0]["记录时间"], expected)

    def test_each_detail_sheet_has_its_own_grain_typed_values_and_parent_context(self):
        self.publish("P-01", 物料清单=json.dumps([{"料号": "0007", "数量": "12.5"},
                                            {"供应商": "乙", "数量": 0}]),
                     检验记录=[{"检验日期": "2026-10-01", "合格": False}, {"合格": True}, {"合格": True}])
        self.publish("P-02", 物料清单=[{"料号": "A1", "数量": -1}], 检验记录=[])
        book = self.download()
        self.assertEqual(book.sheetnames, ["追踪表", "物料清单", "检验记录"])
        parents = {r["项目编号"]: r for r in self.records(book.active)}
        self.assertEqual(len(parents), 2)
        self.assertEqual(parents["P-01"]["物料清单（项数）"], 2)
        self.assertEqual(parents["P-01"]["检验记录（项数）"], 3)
        self.assertEqual(parents["P-02"]["检验记录（项数）"], 0)
        self.assertNotIn("物料清单", parents["P-01"])
        self.assertNotEqual(parents["P-01"]["记录ID"], parents["P-02"]["记录ID"])
        rows = self.records(book["物料清单"])
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row["记录ID"], parents[row["主表·项目编号"]]["记录ID"])
            self.assertEqual(row["主表·项目名称"], "同名项目")
        first = [r for r in rows if r["主表·项目编号"] == "P-01"]
        self.assertEqual([(r["明细序号"], r["料号"], r["供应商"], r["数量"]) for r in first],
                         [(1, "0007", None, 12.5), (2, None, "乙", 0)])
        self.assertEqual(sum(r["数量"] for r in rows), 11.5)
        checks = self.records(book["检验记录"])
        self.assertEqual(len(checks), 3)
        self.assertEqual(checks[0]["检验日期"], datetime(2026, 10, 1))
        self.assertIs(checks[0]["合格"], False)
        for sheet in book:
            self.assertEqual(sheet.freeze_panes, "C2")
            table, = sheet.tables.values()
            self.assertEqual(table.autoFilter.ref, sheet.dimensions)
            self.assertEqual(table.column_names, list(next(sheet.values)))
        links = [cell.hyperlink.location for cell in book.active[1] if cell.hyperlink]
        self.assertEqual(links, ["'物料清单'!A1", "'检验记录'!A1"])
        self.assertEqual(book["物料清单"]["A1"].hyperlink.location, "'追踪表'!A1")

    def test_active_fields_and_document_restrictions_apply_to_details_and_counts(self):
        self.kb.active_fields = ["项目编号", "物料清单"]
        self.kb.save(update_fields=["active_fields"])
        self.publish("A", 标题="隐藏标题", 物料清单=[{"料号": "可见", "旧列": "旧密值"}], 检验记录=[{"合格": True}])
        child = KnowledgeBase.objects.create(name="来源", slug="private-child", parent=self.kb,
                                              active_fields=["项目编号"], created_by=self.owner)
        doc = Document.objects.create(kb=child, original_name="报告.pdf", status="completed")
        self.tracker.rows.create(document=doc, status="done", values={"项目编号": "B", "物料清单": [{"料号": "受限"}]})
        book = self.download()
        self.assertEqual(book.sheetnames, ["追踪表", "物料清单"])
        parents = {r["项目编号"]: r for r in self.records(book.active)}
        self.assertIsNone(parents["B"]["物料清单（项数）"])
        self.assertEqual([r["料号"] for r in self.records(book["物料清单"])], ["可见"])
        content = str([list(s.values) for s in book])
        for value in ("同名项目", "隐藏标题", "旧密值", "受限"):
            self.assertNotIn(value, content)

    def test_large_json_is_split_before_the_cell_limit_and_bad_data_is_not_reported_as_zero(self):
        items = [{"料号": f"X-{i}", "供应商": "A" * 80} for i in range(400)]
        self.publish("A", 物料清单=json.dumps(items), 检验记录="invalid JSON")
        book = self.download()
        row, = self.records(book.active)
        self.assertEqual(row["检验记录（项数）"], "格式异常")
        self.assertEqual(row["物料清单（项数）"], 400)
        self.assertEqual(self.records(book["物料清单"])[-1]["料号"], "X-399")
        self.assertEqual(book["检验记录"].max_row, 1)

    def test_long_single_value_aborts_the_download_without_truncating_the_source(self):
        items = [{"料号": str(n)} for n in range(35)] + [{"料号": "X" * 32768}]
        row = self.publish("A", 物料清单=items)
        response = self.client.get(self.url, {"xlsx": 1})
        self.assertEqual(response.status_code, 400)
        self.assertIn("32767", response.json()["message"])
        row.refresh_from_db()
        self.assertEqual(row.values["物料清单"], items)

    def test_dynamic_headers_and_initial_values_do_not_leak_new_proposals(self):
        self.tracker.fields = [{"label": "项目名称"}, {"label": "工期", "type": "number"},
            {"type": "subtable", "label": "记录", "auto": False,
            "fields": [{"label": "明细·项目名称", "caption": "项目名称", "type": "text"},
                       {"label": "编号", "type": "text"}, {"label": "结果", "type": "text"}]}]
        self.tracker.save(update_fields=["fields"])
        row = self.publish("A", 工期="36", 记录=[{"明细·项目名称": "扭力", "编号": 12345678901234567, "结果": "#N/A"}])
        row.proposed_values = {"记录": [{"明细·项目名称": "新草稿"}]}
        row.status = "proposed"
        row.save(update_fields=["status", "proposed_values"])
        sheet = self.download()["记录"]
        record, = self.records(sheet)
        self.assertEqual(record["项目名称"], "扭力")
        self.assertEqual(record["主表·项目名称"], "同名项目")
        self.assertEqual(record["主表·工期"], 36)
        self.assertEqual(record["主表·状态"], "待确认")
        self.assertEqual(record["编号"], "12345678901234567")
        self.assertEqual(sheet["F2"].data_type, "s")
        self.assertNotIn("新草稿", str(list(sheet.values)))

    def test_names_collisions_and_untrusted_cell_text(self):
        labels = ["追踪表", "BOM/部件", "bom:部件", "a" * 33, "a" * 32 + "b", "O'Brien"]
        self.tracker.fields = [detail(label, ("记录ID", "text"), ("=名称", "text")) for label in labels]
        self.tracker.save(update_fields=["fields"])
        self.publish("A", **{label: [{"记录ID": "123", "=名称": "=1+1"}] for label in labels})
        book = self.download()
        self.assertEqual(len({name.casefold() for name in book.sheetnames}), 7)
        for sheet in book.worksheets[1:]:
            self.assertLessEqual(len(sheet.title), 31)
            self.assertNotRegex(sheet.title, r'[:\\/?*\[\]]')
            self.assertEqual(len(set(next(sheet.values))), sheet.max_column)
            self.assertEqual(sheet["E2"].value, "'=1+1")
            self.assertTrue(all(cell.data_type != "f" for row in sheet for cell in row))
        self.assertIn("'O''Brien'!A1", [c.hyperlink.location for c in book.active[1] if c.hyperlink])
