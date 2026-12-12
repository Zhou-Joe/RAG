from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow


class AnalysisNavigationTests(StaticLiveServerTestCase):
    def test_switch_clear_back_forward_preserve_chat_and_scope_exports(self):
        user = get_user_model().objects.create_user("analysis-navigation", is_staff=True)
        kb = KnowledgeBase.objects.create(name="Reports", slug="analysis-reports", is_folder=True, created_by=user)
        child = KnowledgeBase.objects.create(name="Files", slug="analysis-report-files", parent=kb)
        doc = Document.objects.create(kb=child, original_name="Report.pdf", file_type="pdf", status="completed")
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "Name"}])
        for row, name in enumerate(["Alpha", "Beta"], 1):
            TrackerRow.objects.create(tracker=tracker, document=doc, source_row=row, status="done", values={"Name": name})
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("kb:kb_analysis", args=[kb.slug])
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_options())
            try:
                page = browser.new_page()
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie,
                                           "url": self.live_server_url}])
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(url + "?q=Alpha")
                page.evaluate("window.originalChat = document.querySelector('#ragAssistant')")
                source = page.locator("#kbAnalysisSource")
                rows = page.locator("#feedKbSummaryBody")
                total = rows.locator("tr:first-child td:nth-child(2)")
                # Summary rows precede a separate options query. The live test server
                # shares one SQLite connection, so let each screen finish loading.
                options_loaded = page.locator("#feedKbRangeNote .notranslate")

                def expect_total(value):
                    expect(total).to_have_text(value)
                    expect(options_loaded).to_have_count(1)

                expect_total("1")
                source.select_option("documents")
                expect(rows).to_contain_text("PDF")
                expect(options_loaded).to_have_count(1)
                self.assertEqual(parse_qs(urlsplit(page.url).query), {"source": ["documents"]})
                with page.expect_download(), page.expect_request("**/analysis/data/**export=xlsx*") as download:
                    page.locator("#feedKbExport").click()
                self.assertEqual(parse_qs(urlsplit(download.value.url).query)["source"], ["documents"])
                page.go_back()
                expect(page.locator("#feedKbSearch")).to_have_value("Alpha")
                expect_total("1")
                page.locator("#analysisContext a").click()
                expect_total("2")
                expect(page.locator("#feedKbSearch")).to_have_value("")
                page.go_back()
                expect_total("1")
                page.go_forward()
                expect_total("2")
                page.locator("#originalTables summary").click()
                expect(page.locator("#originalTables [data-grid]")).to_contain_text("Beta")
                page.route("**/*_fragment=analysis*", lambda route: route.fulfill(status=503), times=1)
                source.select_option("documents")
                retry = page.locator("#kbAnalysisStatus button")
                expect(retry).to_be_visible()
                expect(source).to_have_value(f"tracker:{kb.slug}")
                expect_total("2")
                retry.click()
                expect(rows).to_contain_text("PDF")
                expect(options_loaded).to_have_count(1)
                expect(source).to_have_value("documents")
                self.assertTrue(page.evaluate("window.originalChat?.isConnected"))
                self.assertEqual(errors, [])
            finally:
                browser.close()
