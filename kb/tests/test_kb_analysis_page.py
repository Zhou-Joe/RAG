import json
from datetime import datetime, timezone
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow, TrackerSheet


class DocumentAnalysisTests(TestCase):
    def setUp(self):
        self.reader = get_user_model().objects.create_user("analysis-reader")
        self.client.force_login(self.reader)
        self.kb = KnowledgeBase.objects.create(name="Reports", slug="reports", is_folder=True)
        self.child = KnowledgeBase.objects.create(name="Report files", slug="report-files", parent=self.kb)
        self.page = reverse("kb:kb_analysis", args=[self.kb.slug])
        self.api = reverse("kb:kb_analysis_data", args=[self.kb.slug])

    def test_empty_tracker_falls_back_to_documents_and_filters_by_upload_time(self):
        KbTracker.objects.create(kb=self.kb, enabled=True)
        pdf = Document.objects.create(kb=self.child, original_name="Inspection.pdf", file_type="pdf",
                                      status="completed", chunk_count=9, description="Quarterly checks")
        txt = Document.objects.create(kb=self.child, original_name="Notes.txt", file_type="txt", status="pending")
        for doc, hour in [(pdf, 15), (txt, 16)]:
            Document.objects.filter(pk=doc.pk).update(created_at=datetime(2026, 12, 1, hour, 30, tzinfo=timezone.utc))
        self.assertContains(self.client.get(self.page), 'data-source="documents"')
        options = self.client.get(self.api, {"kind": "options", "object_field": "文件类型"}).json()
        self.assertEqual(options["object_values"], ["PDF", "TXT"])
        self.assertEqual(options["numeric_fields"], ["索引片段数"])
        self.assertEqual(self.client.get(self.api, {"kind": "summary"}).json()["total_matched"], 2)
        query = {"source": "documents", "kind": "summary", "group": "文件类型", "op": "sum", "measure": "索引片段数",
                 "analysis_search": "quarterly", "analysis_filters": json.dumps([{"field": "处理状态", "value": "已完成"}]),
                 "from": "2026-12-01", "to": "2026-12-01"}
        result = self.client.get(self.api, query).json()
        self.assertEqual(result["total_matched"], 1)
        self.assertEqual(result["groups"][0]["metrics"]["value"], 9)
        export = self.client.get(self.api, {**query, "export": "xlsx"})
        book = load_workbook(BytesIO(export.content), read_only=True)
        self.assertEqual(list(book.active.values)[1][:2], ("PDF", 9))
        book.close()
        trend = self.client.get(self.api, {"kind": "trend", "period": "day", "object_field": "文件类型",
                                           "object_value": ["PDF", "TXT"], "from": "2026-12-01",
                                           "to": "2026-12-02"}).json()
        self.assertEqual([[p["value"] for p in s["points"]] for s in trend["series"]], [[1, None], [None, 1]])
        for params in [{"object_field": "$source_id"}, {"op": "sum", "measure": "文档名"}]:
            self.assertEqual(self.client.get(self.api, {"kind": "trend", **params}).status_code, 400)

    def test_only_visible_current_documents_can_contribute(self):
        hidden = KnowledgeBase.objects.create(name="Restricted", slug="restricted", parent=self.kb, department="Management")
        restricted = KnowledgeBase.objects.create(name="Projected", slug="projected", parent=self.kb,
                                                  category="business", active_fields=["温度"])
        staged = KnowledgeBase.objects.create(name="Sync", slug="syncitem-staged", parent=self.kb)
        for lib, status in [(hidden, "completed"), (restricted, "completed"), (staged, "pending"),
                            (self.child, "superseded"), (self.child, "completed")]:
            Document.objects.create(kb=lib, original_name=f"{lib.slug}-{status}.pdf", status=status)
        hidden_tracker = KbTracker.objects.create(kb=hidden, enabled=True, fields=[{"label": "Private"}])
        self.assertNotContains(self.client.get(self.page), hidden.slug)
        self.assertEqual(self.client.get(self.api, {"kind": "options", "object_field": "文档名"})
                         .json()["object_values"], ["report-files-completed.pdf"])
        for url, params in [(self.page, {}), (self.api, {"kind": "summary"})]:
            self.assertEqual(self.client.get(url, {**params, "source": f"tracker:{hidden_tracker.kb.slug}"}).status_code, 404)
        self.kb.category, self.kb.active_fields = "business", ["温度"]
        self.kb.save()
        self.assertEqual(self.client.get(self.api, {"kind": "summary", "source": "documents"}).status_code, 404)

    def test_paused_tracker_is_optional_for_managers_and_private_to_readers(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=False, fields=[{"label": "Reading"}])
        doc = Document.objects.create(kb=self.child, original_name="Report.pdf", status="completed")
        TrackerRow.objects.create(tracker=tracker, document=doc, status="done", values={"Reading": 9})
        paused = {"kind": "summary", "source": "tracker:reports", "op": "sum", "measure": "Reading"}
        self.assertEqual(self.client.get(self.api, paused).status_code, 404)
        self.assertContains(self.client.get(self.page), 'data-source="documents"')
        self.reader.is_staff = True
        self.reader.save(update_fields=["is_staff"])
        self.assertContains(self.client.get(self.page), "已暂停的追踪表")
        self.assertContains(self.client.get(self.page), 'data-source="documents"')
        self.assertEqual(self.client.get(self.api, paused).json()["groups"][0]["metrics"]["value"], 9)

    def test_empty_and_pending_trackers_and_folders_with_child_designs(self):
        self.assertContains(self.client.get(self.page), "此库暂无可分析的文档或追踪记录。")
        self.assertEqual(self.client.get(self.api, {"kind": "summary"}).json()["total_matched"], 0)
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Pending field"}])
        doc = Document.objects.create(kb=self.child, original_name="Readings.csv", file_type="csv", status="completed")
        TrackerRow.objects.create(tracker=tracker, document=doc, status="pending")
        self.assertContains(self.client.get(self.page), 'data-source="documents"')
        child_tracker = KbTracker.objects.create(kb=self.child, enabled=True, fields=[{"label": "Reading"}])
        TrackerRow.objects.create(tracker=child_tracker, document=doc, status="done", values={"Reading": 8})
        sheet = TrackerSheet.objects.create(tracker=child_tracker, definition={
            "source": "records", "name": "Measurements", "fields": [{"label": "Reading", "type": "number"}],
            "view": {"kind": "detail", "rows": []}})
        self.assertContains(self.client.get(self.page), 'data-source="tracker:report-files"')
        data = self.client.get(self.api, {"kind": "summary", "op": "sum", "measure": "Reading"}).json()
        self.assertEqual((data["sheet_id"], data["groups"][0]["metrics"]["value"]), (sheet.pk, 8))
        self.assertEqual(self.client.get(self.api, {"kind": "summary", "source": "documents"}).json()["total_matched"], 1)
        child_url = reverse("kb:kb_analysis_data", args=[self.child.slug])
        self.assertEqual(self.client.get(child_url, {"kind": "summary", "source": "tracker:reports"}).status_code, 404)


class KnowledgeBaseAnalysisBrowserTests(StaticLiveServerTestCase):
    def test_open_mobile_analysis_and_switch_between_rows_and_documents(self):
        manager = get_user_model().objects.create_user("analysis-browser", is_staff=True)
        folder = KnowledgeBase.objects.create(name="Inspections", slug="analysis-browser", is_folder=True, created_by=manager)
        child = KnowledgeBase.objects.create(name="Reports", slug="analysis-browser-files", parent=folder)
        Document.objects.create(kb=child, original_name="Inspection.pdf", file_type="pdf", status="completed")
        csv = Document.objects.create(kb=child, original_name="Measurements.csv", file_type="csv", status="completed")
        tracker = KbTracker.objects.create(kb=folder, enabled=True, fields=[{"label": "Reading"}])
        for pos, value in enumerate([7, 9], 1):
            TrackerRow.objects.create(tracker=tracker, document=csv, source_row=pos, status="done", values={"Reading": value})
        self.client.force_login(manager)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                page.goto(self.live_server_url + reverse("kb:manage_detail", args=[folder.slug]))
                page.get_by_role("link", name="数据分析", exact=True).click()
                body = page.locator("#feedKbSummaryBody")
                result = body.locator("tr:first-child td:nth-child(2)")
                expect(result).to_have_text("2")
                page.locator("#feedKbAnalysisControlsToggle").click()
                page.locator('[data-fkd-operation="sum"]').click()
                page.locator("#feedKbMeasure").select_option("Reading")
                page.locator("#feedKbApply").click()
                expect(result).to_have_text("16")
                page.get_by_label("分析来源").select_option("documents")
                expect(body.locator("tr")).to_have_count(2)
                expect(body).to_contain_text("PDF")
                expect(body).to_contain_text("CSV")
                expect(page.locator("#feedKbSummaryInfo")).to_contain_text("匹配 2 条")
                expect(page.get_by_role("button", name="导出 Excel")).to_be_enabled()
                failures = []

                def fail_first_options(route):
                    if parse_qs(urlsplit(route.request.url).query).get("kind") == ["options"] and not failures:
                        failures.append(True)
                        route.fulfill(status=503, content_type="text/plain", body="Temporarily unavailable")
                    else:
                        route.continue_()

                page.route("**/analysis/data/**", fail_first_options)
                page.reload()
                expect(body).to_contain_text("PDF")
                retry = page.get_by_role("button", name="重新加载筛选项")
                expect(retry).to_be_visible()
                retry.click()
                expect(retry).to_be_hidden()
                expect(page.locator("#feedKbAggregateNote")).to_have_text("按文档入库时间统计。")
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
                self.assertEqual(errors, [])
            finally:
                browser.close()
