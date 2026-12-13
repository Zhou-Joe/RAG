"""Exercise the personal Teams flow without starting the CLI or contacting Microsoft."""
import re
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse


@override_settings(TEAMS_TENANT_ID="", TEAMS_APP_ID="", TEAMS_OWNER_NAME="EnGenie")
class PersonalTeamsBrowserTests(StaticLiveServerTestCase):
    @patch("kb.teams_signin.identity_file", return_value={})
    def test_member_can_pick_chats_without_shared_account_or_bot(self, _identity):
        from playwright.sync_api import expect, sync_playwright

        from kb.browser_runtime import launch_options

        member = get_user_model().objects.create_user("teams-personal")
        self.assertFalse(member.is_staff)
        self.client.force_login(member)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        state = dict(ok=True, signed_in=False, installed=True, account="", signin=None, chats=[])
        group, other = "19:project@thread.v2", "19:private@thread.v2"
        actions = []

        def respond(route):
            request = route.request
            extra = {}
            if request.method == "GET":
                if state["signin"]:
                    state.update(signed_in=True, account="member@example.com", signin=None)
            else:
                body = request.post_data.replace("\r\n", "\n")
                action = re.search(r'name="action"\n\n(\w+)', body)[1]
                actions.append(action)
                if action == "start":
                    state["signin"] = dict(user_code="CODE-123", verification_uri="https://microsoft.com/devicelogin")
                elif action == "list":
                    extra["recent"] = [dict(id=group, name="Project", type="group")]
                elif action == "chats":
                    state["chats"] = re.search(r'name="chats"\n\n(.*?)\n--', body, re.S)[1].splitlines()
                elif action == "check":
                    extra["unreadable"] = []
                elif action == "signout":
                    state.update(signed_in=False, connected=False, account="", chats=[], error="")
            route.fulfill(json={**state, **extra})

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([dict(name=settings.SESSION_COOKIE_NAME, url=self.live_server_url, value=cookie)])
                page.add_init_script("localStorage.setItem('fos-language', 'en')")
                page.route(self.live_server_url + reverse("accounts:teams_personal_api"), respond)
                page.goto(self.live_server_url + reverse("accounts:profile"))
                profile = page.locator("#teams-chat")
                expect(profile.locator("form")).to_have_count(0)
                expect(profile.locator("a")).to_have_text("My Teams account")
                profile.locator("a").click()
                expect(page.locator(".settings-navigation [aria-current=page]")).to_have_text("My Teams account")
                section = page.locator(".teams-personal")
                expect(section.locator(".tp-example")).to_contain_text("Hi EnGenie")
                section.locator("[data-act=start]").click()
                expect(section.locator("[data-user-code]")).to_have_text("CODE-123")
                expect(section.locator("[data-url]")).to_have_attribute("href", "https://microsoft.com/devicelogin")
                self.assertNotIn("CODE-123", page.evaluate("JSON.stringify([localStorage, sessionStorage])"))
                expect(section.locator("[data-account]")).to_have_text("member@example.com", timeout=8000)
                expect(section.locator("[data-user-code]")).to_be_empty()
                section.locator("summary").click()
                section.locator("[data-chats]").fill(other)
                section.locator("[data-act=list]").click()
                section.get_by_role("checkbox", name="Project").check()
                expect(section.locator("[data-act=check]")).to_be_disabled()
                section.locator("[data-act=chats]").click()
                section.locator("[data-act=check]").click()
                expect(section.locator("[data-result]")).to_have_text("EnGenie can read all selected chats.")
                self.assertEqual(state["chats"], [other, group])
                self.assertTrue(section.evaluate("e => e.scrollWidth <= e.clientWidth"))
                page.once("dialog", lambda dialog: dialog.accept())
                section.locator("[data-act=signout]").click()
                expect(section.locator("[data-act=start]")).to_be_visible()
                expect(section.locator("[data-chats]")).to_have_value("")
                self.assertEqual(actions, ["start", "list", "chats", "check", "signout"])

                # An expired connection can still be removed when the CLI is missing.
                state.update(connected=True, installed=False, account="member@example.com",
                             error="Teams 登录已失效，请退出后重新登录。")
                page.reload()
                expect(section.locator("[data-error]")).to_contain_text("Your Teams session has expired.")
                expect(section.locator("[data-act=start]")).to_be_hidden()
                page.once("dialog", lambda dialog: dialog.accept())
                section.locator("[data-act=signout]").click()
                expect(section.locator("[data-act=signout]")).to_be_hidden()
                self.assertFalse(state["connected"])
            finally:
                browser.close()
