from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import DesktopReportNotice, FeedReportDelivery, FeedReportPlan, KnowledgeBase, KnowledgeFeed


class InboxNavigationTests(StaticLiveServerTestCase):
    def test_older_reports_and_back_keep_the_page_alive(self):
        user = get_user_model().objects.create_user("inbox-reader")
        kb = KnowledgeBase.objects.create(name="Park", slug="park-inbox", created_by=user,
                                          visibility="individual", category="business")
        feed = KnowledgeFeed.objects.create(kb=kb, mode="push", created_by=user)
        plan = FeedReportPlan.objects.create(feed=feed, created_by=user)
        expiry = timezone.now() + timedelta(days=1)
        for number in range(31):
            delivery = FeedReportDelivery.objects.create(plan=plan, request_key=str(number), expires_at=expiry)
            DesktopReportNotice.objects.create(delivery=delivery, recipient=user, title=f"Update {number}")
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_options())
            page = browser.new_page()
            page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
            page.goto(self.live_server_url + reverse("kb:desktop_reports"))
            page.evaluate("window.inbox = document.querySelector('#reportInbox')")
            reports = page.locator(".inbox-title")
            expect(reports).to_have_count(30)
            page.locator("#reportInbox nav a").click()
            expect(reports).to_have_text(["Update 0"])
            self.assertIn("?before=", page.url)
            self.assertNotIn("history=", page.url)
            page.go_back()
            expect(reports).to_have_count(30)
            expect(reports.first).to_have_text("Update 30")
            self.assertTrue(page.evaluate("window.inbox === document.querySelector('#reportInbox')"))
            browser.close()
