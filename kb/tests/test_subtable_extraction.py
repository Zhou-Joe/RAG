"""One confirmed record can contain several independently extracted sets of rows."""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow
from kb.pdf_reports import Line, extract_report
from kb.tracker import run_extraction


class SubtableExtractionTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user("subtable-extraction")
        self.kb = KnowledgeBase.objects.create(name="巡检", slug="inspections", visibility="individual", created_by=owner)
        self.fields = [
            {"label": "日期"},
            {"label": "读数", "type": "subtable", "date_field": "日期",
             "fields": [{"label": "设备", "type": "text"}, {"label": "温度", "type": "number"}]},
            {"label": "维修", "type": "subtable", "date_field": "日期",
             "fields": [{"label": "零件", "type": "text"}]},
        ]
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=self.fields)

    def document(self, body, **kwargs):
        return Document.objects.create(kb=self.kb, original_name="巡检报告.txt", status="completed",
                                       file_type="txt", md_content=body, **kwargs)

    def test_long_arrays_survive_initial_save_and_retries_wait_for_confirmation(self):
        readings = [{"设备": f"水泵-{n}", "温度": n} for n in range(130)]
        parts = [{"零件": "轴承"}]
        doc = self.document("巡检报告")
        payload = {"日期": "2026-07-14", "读数": readings, "维修": parts}
        with patch("kb.tracker._llm_invoke", return_value=json.dumps(payload)) as llm:
            self.assertTrue(run_extraction(doc.pk))
        prompt = llm.call_args.args[0]
        self.assertIn("温度", prompt)
        self.assertIn("零件", prompt)
        row = self.tracker.rows.get()
        self.assertEqual(row.status, "done")
        self.assertGreater(len(row.values["读数"]), 2000)
        self.assertEqual(json.loads(row.values["读数"]), readings)
        self.assertEqual(json.loads(row.values["维修"]), parts)
        original = row.values
        row.status = "pending"
        row.save(update_fields=["status"])
        payload["读数"] = readings[:-1]
        with patch("kb.tracker._llm_invoke", return_value=json.dumps(payload)):
            self.assertTrue(run_extraction(doc.pk))
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(row.values, original)
        self.assertEqual(json.loads(row.proposed_values["读数"]), readings[:-1])

    def test_long_document_uses_nonoverlapping_parts_including_the_middle(self):
        doc = self.document("\n".join(f"泵位-{n} " + "测" * 13000 for n in range(3)))

        def read(prompt):
            # Each part contains just its own reading, including the middle one.
            numbers = [n for n in range(3) if f"泵位-{n}" in prompt]
            self.assertEqual(len(numbers), 1)
            n = numbers[0]
            return json.dumps({"日期": "2026-07-14" if not n else None,
                               "读数": [{"设备": f"设备-{n}", "温度": n}], "维修": []})

        with patch("kb.tracker._llm_invoke", side_effect=read) as llm:
            self.assertTrue(run_extraction(doc.pk))
        self.assertEqual(llm.call_count, 3)
        values = self.tracker.rows.get().values
        self.assertEqual(values["日期"], "2026-07-14")
        self.assertEqual([r["温度"] for r in json.loads(values["读数"])], [0, 1, 2])

    def test_reconfigured_subtable_cannot_publish_an_old_extraction(self):
        doc = self.document("水泵温度 12")

        def reconfigure(prompt):
            self.tracker.fields = self.fields[:1]
            self.tracker.schema_version += 1
            self.tracker.save(update_fields=["fields", "schema_version"])
            return json.dumps({"读数": [{"设备": "水泵", "温度": 12}]})

        with patch("kb.tracker._llm_invoke", side_effect=reconfigure), \
                patch("kb.tracker.run_extraction_async") as retry, \
                self.captureOnCommitCallbacks(execute=True):
            self.assertFalse(run_extraction(doc.pk))
            retry.assert_not_called()
        row = self.tracker.rows.get()
        self.assertEqual(row.status, "pending")
        self.assertEqual(row.values, {})
        self.assertEqual(row.error, "")
        retry.assert_called_once_with(doc.pk, self.tracker.pk)

    def test_pdf_parts_retain_scalar_context_and_append_only_new_rows(self):
        lines = [Line(i, i + 1, "测" * 11000) for i in range(2)]
        prior = {"读数": '[{"设备":"旧数据","温度":1}]'}
        first = {"设备": "甲", "温度": 12}
        second = {"设备": "乙", "温度": 16}
        answers = [{"values": {"日期": "2026-07-14", "读数": [first], "维修": [{"零件": "轴承"}]}},
                   {"values": {"读数": [second], "维修": []}}]
        with patch("kb.pdf_reports.invoke", side_effect=answers) as llm:
            data = extract_report(lines, self.fields, "", prior)["values"]
        self.assertEqual(data["读数"], [first, second])
        self.assertEqual(data["维修"], [{"零件": "轴承"}])
        self.assertEqual(llm.call_args.args[1]["prior_part"], {"日期": "2026-07-14"})
        self.assertNotIn("读数", llm.call_args.args[1]["existing"])

    def test_grouped_record_save_tool_receives_schema_and_keeps_nested_values(self):
        item = TrackerItem.objects.create(tracker=self.tracker, name="巡检 1")
        doc = self.document("泵 A 温度 25", tracker_item=item)
        self.document("零件：轴承", tracker_item=item)
        row = TrackerRow.objects.create(tracker=self.tracker, item=item)
        result = [{"tool": "save_record", "updates": [
            {"field": "读数", "value": [{"设备": "泵 A", "温度": 25}]},
            {"field": "维修", "value": [{"零件": "轴承"}]}]}]
        with patch("kb.tracker_record_research.invoke", return_value=result) as llm:
            self.assertTrue(run_extraction(doc.pk))
        llm.assert_called_once()
        task = json.loads(llm.call_args.args[1][0]["content"])
        self.assertEqual(task["fields"][1]["fields"], self.fields[1]["fields"])
        self.assertEqual(task["fields"][2]["type"], "subtable")
        row.refresh_from_db()
        self.assertEqual(json.loads(row.values["读数"]), [{"设备": "泵 A", "温度": 25}])
        self.assertEqual(json.loads(row.values["维修"]), [{"零件": "轴承"}])
