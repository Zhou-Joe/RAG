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

    def test_staging_a_paddle_preset_does_not_change_ovis_until_selected(self):
        self.client.force_login(get_user_model().objects.create_user("ocr-admin", is_staff=True))
        cfg = SiteConfig.get()
        cfg.ocr_api_base, cfg.ocr_model, cfg.ocr_api_key = "http://localhost:8889/v1", "OvisOCR3", "ovis-only"
        cfg.save()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844})
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(self.live_server_url + reverse("kb:settings"))
                presets = page.locator('.cfg-switch[data-cat="ocr"]')
                presets.select_option("__new__")
                page.get_by_label("OCR service", exact=True).select_option("PaddleOCR-VL-1.8")
                expect(page.locator("#cfg-ocr_api_key")).to_have_value("")
                expect(page.locator("#cfg-ocr_api_base")).to_have_value("")
                expect(page.locator("#cfg-ocr_model")).to_have_value("PaddleOCR-VL-1.8")
                expect(page.locator("#cfgTestDraft")).to_be_visible()
                limit = page.get_by_label("Concurrent OCR requests", exact=True)
                expect(limit).to_have_value("4")
                limit.select_option("6")
                page.locator("#cfg-ocr_api_base").fill("https://paddle.test/v1")
                page.route("**/kb/settings/", lambda route: route.fulfill(json={
                    "ok": True, "message": "Test page OK"}) if route.request.method == "POST" else route.continue_())
                page.locator("#cfgTestDraft").click()
                expect(page.locator("#cfgTestInfo")).to_have_text("Test page OK")
                page.unroute("**/kb/settings/")
                page.locator("#cfgPresetName").fill("Later")
                self.assertTrue(page.locator("#cfgDialog").evaluate("(el)=>el.scrollWidth <= el.clientWidth"))
                page.get_by_role("button", name="Save only", exact=True).click()
                expect(presets.locator("option", has_text="Later")).to_have_count(1)
                expect(page.locator("#cfgOcrProvider")).to_have_text("OvisOCR3")
                page.locator('[data-edit="ocr"]').click()
                expect(page.locator("#cfg-ocr_api_key")).to_have_value("ovis-only")
                expect(limit).to_have_value("4")
                page.locator("#cfgCancel").click()
                presets.select_option(label="Later")
                expect(page.locator("#cfgOcrProvider")).to_have_text("PaddleOCR-VL-1.8")
                page.locator('[data-edit="ocr"]').click()
                expect(page.locator("#cfg-ocr_api_key")).to_have_value("")
                expect(page.locator("#cfgOcrService")).to_have_value("PaddleOCR-VL-1.8")
                expect(limit).to_have_value("6")
                page.locator("#cfgOcrService").select_option("OvisOCR3")
                expect(page.locator("#cfgPresetName")).to_have_value("")
                expect(page.locator("#cfgTestDraft")).to_be_hidden()
            finally:
                browser.close()
