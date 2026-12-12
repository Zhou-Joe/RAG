"""The analysis page and chat must use the same scoped, granular records."""
import json
from io import BytesIO
from tempfile import TemporaryDirectory

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook
from playwright.sync_api import expect, sync_playwright

from kb.analysis_exports import agent_analysis, query_analysis, validate_analysis_snapshot
from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow
from kb.tracker_query import TrackerQuery
from kb.tracker_visualizations import agent_visualization, validate_visualization_snapshot


class SubtableFixtures:
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user("detail-reader")
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name="巡检", slug="inspection", is_folder=True,
                                                visibility="individual", created_by=self.user)
        self.child = KnowledgeBase.objects.create(name="报告", slug="reports", parent=self.kb,
                                                   visibility="individual", created_by=self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[
            {"label": "日期"}, {"label": "编号"},
            {"label": "指标", "type": "subtable", "date_field": "日期", "fields": [
                {"label": "项目", "type": "text"}, {"label": "读数", "type": "number"},
                {"label": "单位", "type": "text"}]}
        ])
        self.first = self.report("2025-02-01", "A", 7)
        self.report("2026-02-01", "A", 9)
        self.report("2026-02-01", "B", 22)
        self.api = reverse("kb:kb_analysis_data", args=[self.kb.slug])
        self.original = reverse("kb:kb_original_table", args=[self.kb.slug])
        self.source = "subtable:inspection:指标"
        self.trend = {"kind": "trend", "period": "year", "object_field": "项目", "object_value": ["温度"],
                      "op": "avg", "measure": "读数", "from": "2025-01-01", "to": "2026-12-31",
                      "analysis_filters": json.dumps([{"field": "编号", "op": "eq", "value": "A"}])}

    def report(self, day, name, reading, unit="℃"):
        doc = Document.objects.create(kb=self.child, original_name=f"{day}_{name}.pdf", status="completed")
        return TrackerRow.objects.create(tracker=self.tracker, document=doc, status="done", values={
            "日期": day, "编号": name, "指标": json.dumps([
                {"项目": "温度", "读数": reading, "单位": unit},
                {"项目": "流量", "读数": 200, "单位": "L/s"}
            ], ensure_ascii=False)})


class SubtableAnalysisTests(SubtableFixtures, TestCase):
    def test_source_can_be_selected_for_original_rows_and_summary_without_replacing_main(self):
        page = reverse("kb:kb_analysis", args=[self.kb.slug])
        self.assertContains(self.client.get(page), 'data-source="tracker:inspection"')
        panel = self.client.get(page, {"source": self.source, "_fragment": "analysis"})
        self.assertContains(panel, 'data-source="subtable:inspection:指标"')
        self.assertContains(panel, "明细子表 · 指标")
        options = self.client.get(self.api, {"source": self.source, "kind": "options", "object_field": "项目"}).json()
        self.assertEqual(set(options["object_values"]), {"温度", "流量"})
        self.assertEqual(options["date_field"], "日期")
        self.assertIn("读数", options["numeric_fields"])
        original = self.client.get(self.original, {"source": self.source, "from": "2026-01-01"}).json()
        self.assertEqual(original["total"], 4)
        self.assertIn("编号", original["fields"])
        self.assertNotIn("指标", original["fields"])
        self.assertEqual(original["default_field"], "日期")
        result = self.client.get(self.api, {"source": self.source, "kind": "summary", "group": "项目",
                                           "from": "2026-01-01"}).json()
        self.assertEqual(result["total_matched"], 4)
        self.assertEqual({group["by"]["项目"]: group["metrics"]["value"] for group in result["groups"]},
                         {"温度": 2, "流量": 2})
        self.assertEqual(self.client.get(self.api, {"source": self.source, "kind": "options",
                                                   "date_field": "不存在"}).status_code, 400)

    def test_trend_filters_inherited_values_preserves_units_and_exports(self):
        params = {**self.trend, "source": self.source}
        data = self.client.get(self.api, params).json()
        self.assertEqual([point["value"] for point in data["series"][0]["points"]], [7, 9])
        self.assertEqual(data["measure_unit"], "℃")
        self.assertEqual(data["subtable"], "指标")
        xlsx = self.client.get(self.api, {**params, "export": "xlsx"})
        book = load_workbook(BytesIO(xlsx.content), read_only=True)
        try:
            self.assertEqual([row[1] for row in list(book.active.values)[1:]], [7, 9])
        finally:
            book.close()
        self.report("2025-08-01", "A", 100, unit="℉")
        response = self.client.get(self.api, params)
        self.assertEqual(response.status_code, 400)
        self.assertIn("单位", response.json()["message"])

    def test_chat_snapshots_recheck_subtable_access_and_parent_status(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(DATA_DIR=directory))
        service = TrackerQuery(lambda kb: True)
        params = {**self.trend, "subtable": "指标", "date_field": "日期"}
        text = agent_analysis(self.user, service.allowed, service, self.kb.slug, params, "plot")
        self.assertEqual(json.loads(text)["analysis"]["subtable"], "指标")
        snapshot = service.evidence[-1]
        self.assertTrue(validate_analysis_snapshot(snapshot, self.user))
        agent_visualization(self.user, service.allowed, service, self.kb.slug, {
            "kind": "table", "subtable": "指标", "columns": ["日期", "项目", "读数"]})
        visual = service.evidence[-1]
        self.assertEqual(len(visual["chart"]["rows"]), 6)
        self.assertTrue(validate_visualization_snapshot(visual, self.user))
        Document.objects.filter(pk=self.first.document_id).update(status=Document.Status.DISABLED)
        self.assertFalse(validate_analysis_snapshot(snapshot, self.user))
        self.assertFalse(validate_visualization_snapshot(visual, self.user))
        self.tracker.enabled = False
        self.tracker.save(update_fields=["enabled"])
        self.assertEqual(self.client.get(self.api, {"source": self.source, "kind": "options"}).status_code, 404)
        with self.assertRaises(ValueError):
            query_analysis(self.user, self.kb.slug, params)


class SubtableAnalysisBrowserTests(SubtableFixtures, StaticLiveServerTestCase):
    def test_analyze_detail_from_mobile_picker(self):
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie,
                                           "url": self.live_server_url}])
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(self.live_server_url + reverse("kb:kb_analysis", args=[self.kb.slug]))
                page.get_by_label("分析来源").select_option(self.source)
                expect(page.locator("#feedKbSummaryBody")).to_contain_text("温度")
                page.locator("#feedKbAnalysisControlsToggle").click()
                page.locator('[data-fkd-mode="trend"]').click()
                page.locator('[data-fkd-operation="avg"]').click()
                page.locator("#feedKbMeasure").select_option("读数")
                page.locator('[data-fkd-period="month"]').click()
                page.locator("#feedKbObjectToggle").click()
                expect(page.locator("#feedKbTrendField")).to_have_value("项目")
                page.locator('#feedKbObjectOptions input[data-object="温度"]').check()
                page.locator("#feedKbObjectDone").click()
                page.locator("#feedKbApply").click()
                expect(page.locator("#feedKbSummaryInfo")).to_contain_text("℃")
                page.locator("#originalTables summary").click()
                expect(page.locator("#originalTables tbody tr")).to_have_count(6)
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
                self.assertEqual(errors, [])
            finally:
                browser.close()
