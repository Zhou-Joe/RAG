from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import SiteConfig


@override_settings(LLM_REASONING_EFFORT="", LLM_EXTRA_BODY={})
class ReasoningSettingsBrowserTests(StaticLiveServerTestCase):
    def test_save_reopen_and_reset_effort_and_render_ocr_status(self):
        self.client.force_login(get_user_model().objects.create_user("model-admin", is_staff=True))
        url = self.live_server_url + reverse("kb:settings")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page()
                page.context.add_cookies([{"name":settings.SESSION_COOKIE_NAME, "url":self.live_server_url,
                                           "value":self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(url)
                for level, expected in [("high", "high"), ("none", "none"), ("", "Model default")]:
                    page.locator('[data-edit="llm"]').click()
                    effort = page.get_by_label("Reasoning effort", exact=True)
                    effort.select_option(level)
                    page.locator("#cfgPresetName").fill("Office")
                    page.locator("#cfgSave").click()
                    expect(page.locator(".cfg-row").first.locator(".cfg-model")).to_contain_text(expected)
                    page.reload()
                    page.locator('[data-edit="llm"]').click()
                    expect(effort).to_have_value(level)
                    page.locator("#cfgCancel").click()
                page.route("**/kb/settings/test/", lambda route: route.fulfill(json={
                    "results":{"ocr":{"ok":None,"status":200,"detail":"Pending"}}}))
                page.locator('[data-test="ocr"]').click()
                result = page.locator("#testResults")
                expect(result).to_contain_text("OvisOCR3")
                expect(result).to_contain_text("Pending")
                for char in "✓✗△⏳⚠":
                    expect(result).not_to_contain_text(char)
            finally:
                browser.close()
        self.assertEqual(SiteConfig.get().llm_reasoning_effort, "")
