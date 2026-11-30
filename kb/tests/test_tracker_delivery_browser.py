from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb import connector_agent
from kb.browser_runtime import launch_options
from kb.models import FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed
from kb.tests.test_connector import FakeModel, call
from kb.tests.test_report_digest import CONFIG
from kb.tests.test_tracker_delivery import WORKFLOW, daily_spec


@override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
class TrackerDeliveryBrowserTests(StaticLiveServerTestCase):
    def test_open_tracker_save_settings_review_digest_and_pause_on_mobile(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)):
            owner = get_user_model().objects.create_user("mobile-owner")
            kb = KnowledgeBase.objects.create(name="合同台账", slug="contracts", created_by=owner,
                                             visibility="individual", is_folder=True)
            tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "Contract"}])
            tracker.rows.create(status="done", values={"Contract": "Lease 42"})
            self.client.force_login(owner)
            session = self.client.cookies[settings.SESSION_COOKIE_NAME].value
            spec = daily_spec(trigger={"condition": {"digest": "Only send for Lease 42."}})
            reply = json.dumps({"send": True, "reason": "Lease 42 qualifies.", "summary": "Review Lease 42."})
            with sync_playwright() as playwright, \
                    patch("kb.collector_api.start_async", side_effect=connector_agent.run), \
                    patch("kb.agent._get_llm", return_value=FakeModel([call("preview_triggered_report", {"report": spec})])), \
                    patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                    patch("kb.report_digest._call_digest_model", return_value=reply), \
                    patch("kb.feed_reports.post_workflow") as mail:
                browser = playwright.chromium.launch(**launch_options())
                try:
                    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                    context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": session, "url": self.live_server_url}])
                    page = context.new_page()
                    page.set_default_timeout(7000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
                    page.locator("#trackerDeliveryEntry").click()
                    page.locator("#deliverySettings summary").click()
                    page.locator("#trackerEmailWorkflow").fill(WORKFLOW)
                    page.locator("#trackerDeliveryForm button").click()
                    expect(page.locator('[data-workflow-state="email"]')).to_have_text("已保存")
                    plan_id = parse_qs(urlsplit(page.url).query)['plan'][0]
                    self.assertNotIn(WORKFLOW, page.content())
                    page.locator("#deliverySettings summary").click()
                    page.locator(".cx-prompt").last.click()
                    self.assertIn("合同", page.locator("#connectorPrompt").input_value())
                    page.locator("#connectorSend").click()
                    expect(page.locator(".cx-preview")).to_contain_text("Lease 42 qualifies.", timeout=15000)
                    page.locator("[data-cx-enable]").click()
                    expect(page.locator("#trackerDeliveryToggle")).to_have_text("暂停投递")
                    page.locator("#trackerDeliveryToggle").click()
                    expect(page.locator("#trackerDeliveryStatus")).to_contain_text("已暂停")
                    page.reload()
                    expect(page.locator(".cx-preview")).to_contain_text("Only send for Lease 42.")
                    expect(page.locator("#trackerDeliveryToggle")).to_have_text("恢复投递")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    page.set_viewport_size({"width": 1280, "height": 900})
                    page.locator("#connectorNew").click()
                    expect(page.locator("#connectorWelcome")).to_be_visible()
                    expect(page.locator("#trackerDeliveryToggle")).to_be_hidden()
                    page.locator("#trackerPlanSelect").select_option(plan_id)
                    expect(page.locator(".cx-preview")).to_contain_text("Lease 42 qualifies.")
                    self.assertFalse(errors, errors)
                    mail.assert_not_called()
                finally:
                    browser.close()
            self.assertEqual(FeedReportPlan.objects.count(), 1)
            self.assertFalse(KnowledgeFeed.objects.exists())
