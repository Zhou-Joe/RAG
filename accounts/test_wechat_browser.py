"""Personal WeChat screen and polling. The browser never connects to WeChat."""
import re
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatBrowserTests(StaticLiveServerTestCase):
    def test_site_switch_controls_personal_settings_without_restarting(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options

        self.client.force_login(get_user_model().objects.create_user("wx-admin", is_staff=True))
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("kb:settings")
        profile = self.live_server_url + reverse("accounts:profile")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                page.context.add_cookies([dict(name=settings.SESSION_COOKIE_NAME, url=self.live_server_url, value=cookie)])
                switch = page.locator("#wechatSetting")
                link = page.locator(".settings-navigation").get_by_role("link", name="微信接入")
                page.goto(url)
                switch.get_by_role("button", name="开启微信接入").click()
                expect(switch.locator(".state-pill")).to_have_text("已开启")
                page.goto(profile)
                expect(link).to_be_visible()
                page.goto(url)
                switch.get_by_role("button", name="关闭微信接入").click()
                expect(switch.locator(".state-pill")).to_have_text("已关闭")
                page.goto(profile)
                expect(link).to_have_count(0)
            finally:
                browser.close()

    @patch("kb.teams_signin.identity_file", return_value={})
    def test_member_can_connect_verify_and_disconnect_on_mobile(self, _identity):
        from playwright.sync_api import expect, sync_playwright

        from kb.browser_runtime import launch_options
        from kb.models import SiteConfig

        SiteConfig.objects.create(wechat_enabled=True)

        user = get_user_model().objects.create_user("wx-member")
        self.client.force_login(user)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        code = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0l"
                "EQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
        state = dict(ok=True, enabled=False, state="off")
        posts = []

        def respond(route):
            request = route.request
            if request.method == "POST":
                body = request.post_data.replace("\r\n", "\n")
                fields = dict(re.findall(r'name="(\w+)"\n\n([^\n]+)', body))
                action = fields["action"]
                posts.append((action, fields.get("session"), fields.get("pin")))
                if action == "start":
                    state.update(state="waiting", session="temp-qr", qr=code)
                elif action == "poll":
                    state.pop("qr", None)
                    state.update(state="scanned" if state["state"] == "waiting" else "pin")
                elif action == "pin":
                    state.update(state="connected", online=False, session="bound")
                elif action == "disconnect":
                    state.clear()
                    state.update(ok=True, enabled=True, state="off")
            route.fulfill(json=state)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([dict(name=settings.SESSION_COOKIE_NAME, url=self.live_server_url, value=cookie)])
                page.add_init_script("localStorage.setItem('fos-language', 'en')")
                page.route(self.live_server_url + reverse("accounts:wechat_api"), respond)
                page.goto(self.live_server_url + reverse("accounts:profile"))
                nav = page.locator(".settings-navigation")
                expect(nav.get_by_role("link", name="WeChat", exact=True)).to_be_visible()
                self.assertTrue(nav.evaluate("e => e.scrollWidth <= e.clientWidth"))
                nav.get_by_role("link", name="WeChat", exact=True).click()
                expect(nav.locator("[aria-current=page]")).to_have_text("WeChat")
                section = page.locator(".wx-connect")
                status = section.locator("[data-status]")
                start = section.locator("[data-act=start]")
                refresh = section.locator("[data-act=refresh]")
                disconnect = section.locator("[data-act=disconnect]")
                pin = section.locator("#wxPin")
                expect(status).to_have_text("WeChat is disabled")
                expect(start).to_be_hidden()
                state.update(enabled=True)
                refresh.click()
                expect(start).to_be_visible()
                self.assertEqual(posts, [])
                start.click()
                expect(section.locator("img")).to_have_attribute("src", code)
                self.assertTrue(section.evaluate("e => e.scrollWidth <= e.clientWidth"))
                expect(status).to_have_text("PIN required", timeout=10000)
                self.assertIsNone(section.locator("img").get_attribute("src"))
                pin.fill("00aB75")
                pin.press("Enter")
                expect(status).to_have_text("Connected")
                expect(pin).to_have_value("")
                expect(section.locator("[data-service]")).to_have_text("Waiting for the message service")
                state.update(online=True, last_seen="2026-12-13T00:00:00+00:00")
                refresh.click()
                expect(section.locator("[data-service]")).to_have_text("Message service online")
                expect(section.locator("[data-last]")).to_be_visible()
                self.assertEqual(posts[-1], ("pin", "temp-qr", "00aB75"))
                stored = page.evaluate("JSON.stringify([localStorage, sessionStorage])")
                for value in (code, "temp-qr", "00aB75"):
                    self.assertNotIn(value, stored)
                state.update(state="invalid")
                refresh.click()
                expect(status).to_have_text("Session expired")
                expect(start).to_have_text("Reconnect")
                page.once("dialog", lambda dialog: dialog.accept())
                disconnect.click()
                expect(status).to_have_text("Not connected")
                self.assertEqual(posts[-1], ("disconnect", "bound", None))

                state.update(state="expired", session="old")
                refresh.click()
                expect(start).to_have_text("Get new QR code")
                start.click()
                expect(status).to_have_text("Ready to scan")
                disconnect.click()
                expect(status).to_have_text("Not connected")
                self.assertIsNone(section.locator("img").get_attribute("src"))
                self.assertEqual(posts[-1], ("disconnect", "temp-qr", None))
            finally:
                browser.close()
