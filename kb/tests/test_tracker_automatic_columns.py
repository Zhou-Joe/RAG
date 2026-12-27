"""Automatic detail discovery is part of normal extraction and approved writes."""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from kb.library_setup import library_settings
from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.pdf_reports import Line, extract_report
from kb.tracker import run_extraction
from kb.tracker_prompt import tracker_headers
from kb.tracker_query import TrackerQuery
from kb.tracker_subtables import configure, save_configuration, write_approved


class AutomaticDetailTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user("detail-auto-owner")
        self.client.force_login(owner)
        self.kb = KnowledgeBase.objects.create(name="报告", slug="auto-detail", visibility="individual", created_by=owner)
        self.url = reverse("kb:tracker", args=[self.kb.slug])
        self.hint = "必须包含参考范围和单位"
        self.raw = json.dumps([{"label": "指标", "auto": True, "instruction": self.hint}])
        _, fields = library_settings({"purpose": "records", "record_fields": "报告日期,体检日期,指标",
                                      "subtable_specs": self.raw})
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=fields, schema_version=1)

    def document(self, **kwargs):
        return Document.objects.create(kb=self.kb, original_name="数据.txt", file_type="txt", status="completed",
                                       md_content="报告正文", **kwargs)

    def schema(self):
        self.tracker.refresh_from_db()
        return {f["label"]: f["type"] for f in self.tracker.fields[-1]["fields"]}

    def post(self, **data):
        response = self.client.post(self.url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(response.json()["ok"], response.content)

    def test_one_model_call_infers_columns_for_chat_and_future_documents(self):
        self.assertEqual(self.schema(), {})
        self.assertEqual(self.tracker.fields[-1]["date_field"], "体检日期")
        first = [{"项目": "TC", "结果": "<0.1", "单位": "mmol/L", "参考范围": None},
                 {"项目": "TG", "结果": 2.3, "单位": "mmol/L"}]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"体检日期": "2024-12-23", "指标": first})) as llm:
            self.assertTrue(run_extraction(self.document().pk))
        llm.assert_called_once()
        self.assertIn(self.hint, llm.call_args.args[0])
        self.assertIn("自动确定", llm.call_args.args[0])
        schema = self.schema()
        self.assertEqual(schema, {"项目": "text", "结果": "number", "单位": "text", "参考范围": "text"})
        scope = KnowledgeBase.objects.filter(pk=self.kb.pk)
        self.assertEqual(tracker_headers(self.kb, scope)["tables"][0]["subtables"][0]["fields"], schema)
        second = [{"项目": "TG", "结果": 3.7, "单位": "mmol/L", "异常标志": "高"}]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"体检日期": "2025-12-23", "指标": second})) as llm:
            self.assertTrue(run_extraction(self.document().pk))
        self.assertIn("参考范围", llm.call_args.args[0])
        self.assertNotIn("mmol/L", llm.call_args.args[0])
        self.assertEqual(self.schema(), {**schema, "异常标志": "text"})
        self.assertEqual(self.tracker.schema_version, 1)
        query = TrackerQuery(lambda kb: kb.pk == self.kb.pk, source_libraries=scope)
        data = query.lookup(kb_slug=self.kb.slug, subtable="指标", filters=[{"field": "项目", "value": "TG"}],
                            metrics=[{"op": "avg", "field": "结果"}])
        self.assertEqual(data["groups"][0]["metrics"]["avg"], 3.0)

    def test_historical_names_are_guidance_and_local_columns_can_differ(self):
        from kb.tracker_subtables import display_detail
        initial = [{"检验项目": "TC", "检测结果": 4.5, "单位": "mmol/L", "参考范围": "3-5"}]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"指标": initial})):
            self.assertTrue(run_extraction(self.document().pk))
        incoming = [{"检测项目": "尿酸", "测定值": 320, "计量单位": "μmol/L", "检测方法": "酶法"}]
        doc = self.document()
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"指标": incoming})) as llm:
            self.assertTrue(run_extraction(doc.pk))
        prompt = llm.call_args.args[0]
        self.assertIn("历史列名", prompt)
        self.assertIn("检测结果", prompt)
        self.assertNotIn("TC", prompt)
        self.assertEqual(list(self.schema()), ["检验项目", "检测结果", "单位", "参考范围", "检测方法"])
        row = self.tracker.rows.get(document=doc)
        self.assertEqual(row.details.get().values["检测结果"], 320)
        display = display_detail(row.values["指标"], self.tracker.fields[-1])
        self.assertEqual(display["columns"], ["检验项目", "检测结果", "单位", "检测方法"])
        self.assertEqual(display["rows"], [["尿酸", 320, "μmol/L", "酶法"]])
        # Both labels in the same report are distinct. Never silently drop either value.
        distinct = [{"检验项目": "TC", "测定值": 5, "检测结果": "异常"}]
        doc = self.document()
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"指标": distinct})):
            self.assertTrue(run_extraction(doc.pk))
        values = self.tracker.rows.get(document=doc).details.get().values
        self.assertEqual((values["测定值"], values["检测结果"]), (5, "异常"))

    def test_new_header_list_overrides_old_columns_and_keeps_inherited_fields_distinct(self):
        from kb.tracker_subtables import display_detail, requested_columns
        self.assertFalse(requested_columns("请提取报告中的所有项目，保留单位"))
        self.assertFalse(requested_columns("Include units, extract each measurement"))
        self.assertEqual(requested_columns("列名：名称、结果"), ["名称", "结果"])
        doc = self.document()
        row = self.tracker.rows.create(document=doc, status="pending",
            values={"报告日期":"2026-12-01", "指标":'[{"旧项目":"旧值不应进入提示","结果":123}]'})
        self.post(action="config_save", fields_text="报告日期\n指标",
                  subtable_specs=json.dumps([{"label":"指标", "auto":True,
                                               "instruction":"名称，报告日期，结果\n结果保留小数"}]))
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({
                "报告日期":"2026-12-01", "指标":[{"名称":"A", "报告日期":"2026-11-30", "结果":0, "备注":"extra"}]})) as llm:
            self.assertTrue(run_extraction(doc.pk))
            self.assertNotIn("旧值不应进入提示", llm.call_args.args[0])
            self.assertIn("结果保留小数", llm.call_args.args[0])
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        value = row.proposed_values["指标"]
        self.assertEqual(json.loads(value), [{"名称":"A", "明细·报告日期":"2026-11-30", "结果":0}])
        self.tracker.refresh_from_db()
        detail = display_detail(value, self.tracker.fields[-1])
        self.assertEqual(detail["columns"], ["名称", "报告日期", "结果"])
        self.post(action="row_confirm", row_id=row.pk, choices=json.dumps({"指标":"new"}))
        self.assertEqual(row.details.get().values["报告日期"], "2026-12-01")
        self.assertEqual(row.details.get().values["明细·报告日期"], "2026-11-30")

        # Removing the inherited column must preserve the detail and projection.
        self.post(action="config_save", fields_text="指标", subtable_specs=json.dumps([
            {"label": "指标", "auto": True, "instruction": "名称，报告日期，结果"}]))
        self.tracker.refresh_from_db()
        row.refresh_from_db()
        restored = display_detail(row.values["指标"], self.tracker.fields[0])
        self.assertEqual(restored["rows"][0], ["A", "2026-11-30", 0])
        self.assertEqual(row.details.get().values["报告日期"], "2026-11-30")

    def test_instruction_edit_requeues_only_the_running_record(self):
        doc = self.document()
        def update(*args, **kwargs):
            KbTracker.objects.filter(pk=self.tracker.pk).update(instruction="单位为厘米")
            return '{"报告日期": "old", "指标":[]}'
        with patch("kb.tracker.run_extraction_async") as queued, self.captureOnCommitCallbacks(execute=True), \
                patch("kb.tracker._llm_invoke", side_effect=update):
            self.assertFalse(run_extraction(doc.pk))
        queued.assert_called_once_with(doc.pk, self.tracker.pk)
        row = self.tracker.rows.get()
        self.assertEqual(row.status, "pending")
        self.assertFalse(row.values)

    def test_reference_change_discards_running_extraction_and_requeues(self):
        from django.db.models import F

        doc = self.document()

        def update(*args, **kwargs):
            KbTracker.objects.filter(pk=self.tracker.pk).update(
                reference_version=F("reference_version") + 1, reference_config={"pdf_images": True})
            return '{"报告日期":"old", "指标":[]}'

        with patch("kb.tracker.run_extraction_async") as queued, self.captureOnCommitCallbacks(execute=True), \
                patch("kb.tracker._llm_invoke", side_effect=update):
            self.assertFalse(run_extraction(doc.pk))
        queued.assert_called_once_with(doc.pk, self.tracker.pk)
        row = self.tracker.rows.get()
        self.assertEqual(row.status, "pending")
        self.assertFalse(row.values)

    def test_multi_document_extraction_receives_only_its_own_subtable_history(self):
        old = [{"指标名称": "上份报告项目", "结果": 456}]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps({"指标": old})):
            self.assertTrue(run_extraction(self.document().pk))
        item = TrackerItem.objects.create(tracker=self.tracker, name="下份报告")
        doc = self.document(tracker_item=item)
        self.document(tracker_item=item)
        TrackerRow.objects.create(tracker=self.tracker, item=item)
        reply = [{"tool": "save_record", "updates": [{"field": "指标", "value": [{"指标名称": "TG", "结果": 1}]}]}]
        with patch("kb.tracker_record_research.invoke", return_value=reply) as llm:
            self.assertTrue(run_extraction(doc.pk))
        task = json.loads(llm.call_args.args[1][0]["content"])
        self.assertEqual(task["fields"][-1]["fields"], [{"label": "指标名称", "type": "text"},
                                                      {"label": "结果", "type": "number"}])
        self.assertNotIn("上份报告项目", str(task))

    def test_research_and_segmented_reports_reuse_column_names_only(self):
        item = TrackerItem.objects.create(tracker=self.tracker, name="体检")
        doc = self.document(tracker_item=item)
        self.document(tracker_item=item)
        row = TrackerRow.objects.create(tracker=self.tracker, item=item)
        reply = [{"tool": "save_record", "updates": [{"field": "指标", "value": [{"项目": "TG", "结果": 12}]}]}]
        with patch("kb.tracker_record_research.invoke", return_value=reply) as llm:
            self.assertTrue(run_extraction(doc.pk))
        self.assertIn(self.hint, llm.call_args.args[1][0]["content"])
        self.assertEqual(row.details.get().values["结果"], 12)
        lines = [Line(i, i + 1, "文" * 11000) for i in range(2)]
        batches = [{"values": {"指标": [{"项目": "首段内容", "报告单位": "单位甲"}]}},
                   {"values": {"指标": [{"项目": "其他内容", "报告单位": "单位乙"}]}}]
        with patch("kb.pdf_reports.invoke", side_effect=batches) as llm:
            data = extract_report(lines, self.tracker.fields, "")
        self.assertEqual(len(data["values"]["指标"]), 2)
        last = llm.call_args.args[1]
        self.assertIn("报告单位", last["instruction"])
        self.assertNotIn("首段内容", str(last))
        self.assertEqual(self.tracker.fields[-1]["fields"], [])

    def test_proposed_values_wait_for_approval_and_edits_extend_the_same_schema(self):
        doc = self.document()
        row = self.tracker.rows.create(document=doc, values={"体检日期": "2024-09-14", "指标": "[]"})
        with patch("kb.tracker._llm_invoke", return_value='{"指标":[{"指标":"TG","结果":123}]}'):
            self.assertTrue(run_extraction(doc.pk))
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(self.schema(), {})
        self.post(action="row_confirm", row_id=row.pk, choices=json.dumps({"指标": "new"}))
        self.assertEqual(self.schema(), {"明细·指标": "text", "结果": "number"})
        self.assertEqual(row.details.get().values["明细·指标"], "TG")
        self.post(action="cell_edit", row_id=row.pk, field="指标", value='[{"指标":"TG","结果":5,"单位":"x"}]')
        self.assertEqual(row.details.get().values["单位"], "x")
        self.assertIn("单位", self.schema())

    def test_legacy_rows_require_no_model_or_samples_and_do_not_publish_hidden_keys(self):
        raw = [{"label": "报告日期"}, {"label": "指标"}]
        save_configuration(self.tracker, raw, "")
        first = self.tracker.rows.create(status="done", values={"指标": '[{"项目":"TG","稀有列":1}]'})
        for i in range(31):
            self.tracker.rows.create(status="done", values={"指标": [{"项目": "TC", "结果": i}]})
        hidden = self.document()
        hidden.status = Document.Status.DISABLED
        hidden.save(update_fields=["status"])
        self.tracker.rows.create(status="done", document=hidden, values={"指标": [{"内部列": 9}]})
        bad = self.tracker.rows.create(status="done", values={"指标": '[{"错误": {"嵌套":42}}]'})
        with patch("kb.tracker._llm_invoke") as llm:
            self.post(action="config_save", fields_text="报告日期\n指标", subtable_specs=self.raw)
        llm.assert_not_called()
        self.assertEqual(self.schema(), {"项目": "text", "稀有列": "number", "结果": "number"})
        self.assertEqual(first.details.get().values["稀有列"], 1)
        bad.refresh_from_db()
        self.assertIn("嵌套", bad.values["指标"])
        self.assertFalse(bad.details.exists())
        self.post(action="config_save", fields_text="报告日期\n体检日期\n指标", subtable_specs=self.raw)
        self.assertIn("稀有列", self.schema())
        self.assertEqual(self.tracker.fields[-1]["date_field"], "体检日期")

    def test_stale_claim_cannot_add_columns_or_erase_another_workers_schema(self):
        row = self.tracker.rows.create(status="done")
        other = KbTracker.objects.get(pk=self.tracker.pk)
        self.assertFalse(write_approved(self.tracker, self.tracker.rows.filter(status="running"), {"指标": [{"失效": 1}]}))
        self.assertEqual(self.schema(), {})
        self.assertTrue(write_approved(self.tracker, self.tracker.rows.filter(pk=row.pk), {"指标": [{"项目": "A"}]}))
        second = self.tracker.rows.create(status="done")
        self.assertTrue(write_approved(other, other.rows.filter(pk=second.pk), {"指标": [{"部位": "B"}]}))
        self.assertEqual(self.schema(), {"项目": "text", "部位": "text"})
        self.assertEqual(second.details.get().values["部位"], "B")
        stale = configure([{"label": "体检日期"}, {"label": "指标"}], self.raw, other.fields)
        with self.assertRaises(ValueError):
            save_configuration(other, stale, "")
        self.assertEqual(self.schema(), {"项目": "text", "部位": "text"})
