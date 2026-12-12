"""Pairing stays scoped to a signed-in account, configured bot and verified Teams sender."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import TeamsChatLink
from .teams_link import OWNER_CHANNEL, _generate, bind_owner, consume, linked_user, owner_user, profile_context

TENANT, APP, SENDER, OTHER = (str(uuid4()) for _ in range(4))
ACCOUNT, NEXT_ACCOUNT = str(uuid4()), str(uuid4())
SIGNED = {"account": "site-owner@example.com", "name": "Site Owner", "object_id": ACCOUNT}


@override_settings(TEAMS_TENANT_ID=TENANT, TEAMS_APP_ID=APP)
class TeamsLinkTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("owner")
        self.other = get_user_model().objects.create_user("other")
        self.client.force_login(self.owner)
        self.url = reverse("accounts:teams_link")

    def generate(self):
        response = self.client.post(self.url, {"action": "generate", "user": self.other.pk})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.json()["expires_in"], 600)
        code = response.json()["code"]
        self.assertRegex(code, r"^[0-9A-F]{20}$")
        return code

    def test_profile_has_no_code_and_only_explicit_post_can_generate_one(self):
        self.assertFalse(profile_context(AnonymousUser())["teams_chat_enabled"])
        self.assertEqual(Client().post(self.url, {"action": "generate"}).status_code, 302)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(csrf.post(self.url, {"action": "generate"}).status_code, 403)
        self.assertEqual(self.client.get(self.url, {"action": "generate"}).json(), {"linked": False, "pending": False})
        self.assertEqual(self.client.post(self.url, {"action": "unknown"}).status_code, 400)
        self.assertFalse(TeamsChatLink.objects.exists())
        code = self.generate()
        row = TeamsChatLink.objects.get()
        self.assertEqual(row.user, self.owner)
        self.assertNotIn(code.lower(), row.code_digest.lower())
        self.assertEqual(len(row.code_digest), 64)
        status = self.client.get(self.url)
        self.assertEqual(status.json(), {"linked": False, "pending": True})
        self.assertIn("no-store", status.headers["Cache-Control"])
        page = render_to_string("accounts/_teams_link.html", profile_context(self.owner))
        self.assertIn('id="teams-chat"', page)
        for value in (code, row.code_digest, TENANT, APP):
            self.assertNotIn(value, page)
        self.assertNotIn(code, str(self.client.session.items()))

    def test_consumption_is_single_use_and_removes_hash(self):
        code = self.generate()
        self.assertEqual(consume(code.lower(), TENANT.upper(), APP, SENDER), self.owner)
        self.assertEqual(linked_user(TENANT, APP, SENDER.upper()), self.owner)
        self.assertTrue(profile_context(self.owner)["teams_chat_linked"])
        row = TeamsChatLink.objects.get()
        self.assertIsNone(row.code_digest)
        self.assertIsNone(row.expires_at)
        self.assertIsNotNone(row.linked_at)
        for sender in (SENDER, OTHER):
            with self.assertRaises(ValueError) as error:
                consume(code, TENANT, APP, sender)
            self.assertNotIn(code, str(error.exception))
        self.assertIsNone(linked_user(TENANT, APP, OTHER))
        self.assertEqual(self.client.post(self.url, {"action": "generate"}).status_code, 409)
        self.client.post(self.url, {"action": "cancel"})
        self.assertEqual(linked_user(TENANT, APP, SENDER), self.owner)

    def test_expiration_rotation_cancellation_and_bad_tokens(self):
        first, current = self.generate(), self.generate()
        self.assertNotEqual(first, current)
        self.assertEqual(TeamsChatLink.objects.count(), 1)
        for invalid in (None, "", "bad", "g" * 20, first):
            with self.assertRaises(ValueError):
                consume(invalid, TENANT, APP, SENDER)
        TeamsChatLink.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(ValueError):
            consume(current, TENANT, APP, SENDER)
        self.assertFalse(profile_context(self.owner)["teams_chat_pending"])
        canceled = self.generate()
        self.client.post(self.url, {"action": "cancel"})
        with self.assertRaises(ValueError):
            consume(canceled, TENANT, APP, SENDER)

    def test_scope_never_falls_back_to_a_different_tenant_app_or_sender(self):
        code = self.generate()
        wrong = [(OTHER, APP, SENDER), (TENANT, OTHER, SENDER), (TENANT, APP, "not-a-uuid"),
                 (TENANT, APP, None), (TENANT, APP, "0" * 32)]
        for identity in wrong:
            with self.assertRaises(ValueError):
                consume(code, *identity)
        with override_settings(TEAMS_APP_ID=OTHER):
            with self.assertRaises(ValueError):
                consume(code, TENANT, OTHER, SENDER)
            with self.assertRaises(ValueError):
                consume(code, TENANT, APP, SENDER)
        self.assertEqual(consume(code, TENANT, APP, SENDER), self.owner)
        for identity in wrong:
            self.assertIsNone(linked_user(*identity))
        for settings in ({"TEAMS_APP_ID": ""}, {"TEAMS_TENANT_ID": "bad"}):
            with override_settings(**settings):
                self.assertFalse(profile_context(self.owner)["teams_chat_enabled"])
                self.assertEqual(self.client.post(self.url, {"action": "generate"}).status_code, 404)
                self.assertIsNone(linked_user(TENANT, APP, SENDER))
                self.assertNotIn("teams-chat", render_to_string("accounts/_teams_link.html", profile_context(self.owner)))

    def test_other_account_cannot_reassign_or_unlink_a_bound_teams_identity(self):
        code = self.generate()
        self.assertEqual(consume(code, TENANT, APP, SENDER), self.owner)
        self.client.force_login(self.other)
        self.client.post(self.url, {"action": "unlink", "user": self.owner.pk})
        self.assertEqual(linked_user(TENANT, APP, SENDER), self.owner)
        attempted = self.generate()
        with self.assertRaises(ValueError):
            consume(attempted, TENANT, APP, SENDER)
        self.assertEqual(linked_user(TENANT, APP, SENDER), self.owner)
        self.client.force_login(self.owner)
        self.client.post(self.url, {"action": "unlink"})
        self.assertIsNone(linked_user(TENANT, APP, SENDER))
        for old in (attempted, code):
            with self.assertRaises(ValueError):
                consume(old, TENANT, APP, SENDER)
        self.assertEqual(consume(self.generate(), TENANT, APP, OTHER), self.owner)

    def test_deactivated_accounts_cannot_pair_or_use_a_link(self):
        code = self.generate()
        self.owner.is_active = False
        self.owner.save()
        self.assertFalse(profile_context(self.owner)["teams_chat_enabled"])
        with self.assertRaises(ValueError):
            consume(code, TENANT, APP, SENDER)
        self.owner.is_active = True
        self.owner.save()
        self.assertEqual(consume(self.generate(), TENANT, APP, SENDER), self.owner)
        self.owner.is_active = False
        self.owner.save()
        self.assertIsNone(linked_user(TENANT, APP, SENDER))


@override_settings(TEAMS_TENANT_ID=TENANT, TEAMS_APP_ID=APP)
class TeamsLinkBrowserTests(StaticLiveServerTestCase):
    def test_mobile_code_stays_in_memory_until_linked_and_can_unlink(self):
        from concurrent.futures import ThreadPoolExecutor

        from django.conf import settings
        from django.db import connections
        from playwright.sync_api import expect, sync_playwright

        from kb.browser_runtime import launch_options

        owner = get_user_model().objects.create_user("teams-mobile")
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("accounts:profile") + "#teams-chat"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": cookie}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(url)
                page.set_default_timeout(5000)
                section = page.locator("#teams-chat")
                expect(section.locator("h2")).to_have_text("Teams chat")
                expect(section.locator("[value=cancel]")).to_be_hidden()
                section.locator("[value=generate]").click()
                command = section.locator("code")
                expect(command).to_be_visible()
                value = command.inner_text()
                self.assertRegex(value, r"^link [A-F0-9]{20}$")
                code = value.removeprefix("link ")
                self.assertNotIn(code, page.url)
                self.assertNotIn(code, page.evaluate("JSON.stringify([localStorage, sessionStorage])"))
                self.assertTrue(section.evaluate("e => e.scrollWidth <= e.clientWidth"))
                with ThreadPoolExecutor(max_workers=1) as worker:
                    self.assertEqual(worker.submit(consume, code, TENANT, APP, SENDER).result(), owner)
                    worker.submit(connections.close_all).result()
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(command).to_be_empty()
                expect(section.locator("[data-linked]")).to_be_visible()
                section.locator("summary").click()
                section.locator("[value=unlink]").click()
                expect(section.locator("[value=generate]")).to_be_visible()
            finally:
                browser.close()
        self.assertIsNone(linked_user(TENANT, APP, SENDER))


@override_settings(TEAMS_TENANT_ID=TENANT, TEAMS_APP_ID=APP)
class OwnerChannelLinkTests(TestCase):
    """The owner channel (kb/teams_owner.py) reuses the table and the code: its tenant column holds a fixed marker,
    its app column the signed-in account. The one command the profile page shows links every channel."""

    def setUp(self):
        self.owner = get_user_model().objects.create_user("site-owner")
        self.other = get_user_model().objects.create_user("second-admin")
        self.client.force_login(self.owner)
        self.url = reverse("accounts:teams_link")
        signed = patch("kb.teams_signin.identity_file", return_value=dict(SIGNED))
        signed.start()
        self.addCleanup(signed.stop)

    def test_the_signed_in_account_itself_asks_as_one_user(self):
        self.assertIsNone(owner_user())
        self.assertTrue(bind_owner(self.owner))
        self.assertEqual(owner_user(), self.owner)
        self.assertEqual(linked_user(str(OWNER_CHANNEL), ACCOUNT, ACCOUNT), self.owner)
        context = profile_context(self.owner)
        self.assertEqual((context["teams_chat_linked"], context["teams_chat_partial"]), (True, True))
        self.assertTrue(bind_owner(self.owner))          # again: nothing changes
        self.assertEqual(TeamsChatLink.objects.count(), 1)
        self.assertFalse(bind_owner(self.other))         # this Teams account answers as one user only
        self.assertFalse(bind_owner(AnonymousUser()))
        self.client.post(self.url, {"action": "unlink"})
        self.assertIsNone(owner_user())
        third = get_user_model().objects.create_user("asker")
        self.assertEqual(consume(_generate(third), str(OWNER_CHANNEL), ACCOUNT, SENDER), third)
        self.assertFalse(bind_owner(third))              # one Teams identity per EnGenie account on a channel
        with patch("kb.teams_signin.identity_file", return_value={}):
            self.assertIsNone(owner_user())
            self.assertFalse(bind_owner(self.owner))

    def generate(self):
        response = self.client.post(self.url, {"action": "generate"})
        self.assertEqual(response.status_code, 200)
        return response.json()["code"]

    def test_one_code_links_the_bot_and_the_owner_channel(self):
        code = self.generate()
        self.assertEqual(TeamsChatLink.objects.filter(user=self.owner, object_id__isnull=True).count(), 2)
        context = profile_context(self.owner)
        page = render_to_string("accounts/_teams_link.html", context)
        self.assertIn('data-trigger="EnGenie"', page)
        self.assertIn("Site Owner", page)
        self.assertNotIn(code, page)
        self.assertEqual(consume(code, TENANT, APP, SENDER), self.owner)
        context = profile_context(self.owner)
        self.assertEqual((context["teams_chat_linked"], context["teams_chat_partial"], context["teams_chat_bot"],
                          context["teams_chat_owner"]), (True, True, True, "Site Owner"))
        self.assertIn("还有通道没有绑定", render_to_string("accounts/_teams_link.html", context))
        self.assertEqual(consume(code, str(OWNER_CHANNEL), ACCOUNT, SENDER), self.owner)
        context = profile_context(self.owner)
        self.assertEqual((context["teams_chat_linked"], context["teams_chat_partial"]), (True, False))
        self.assertNotIn("还有通道没有绑定", render_to_string("accounts/_teams_link.html", context))
        self.assertEqual(linked_user(str(OWNER_CHANNEL), ACCOUNT, SENDER.upper()), self.owner)
        self.assertIsNone(linked_user(str(OWNER_CHANNEL), APP, SENDER))
        self.assertIsNone(linked_user(TENANT, ACCOUNT, SENDER))

    def test_the_owner_channel_alone_is_enough_to_pair(self):
        with override_settings(TEAMS_APP_ID=""):
            context = profile_context(self.owner)
            self.assertEqual((context["teams_chat_enabled"], context["teams_chat_bot"], context["teams_chat_owner"],
                              context["teams_chat_trigger"]), (True, False, "Site Owner", "EnGenie"))
            page = render_to_string("accounts/_teams_link.html", context)
            self.assertIn("Site Owner", page)
            self.assertNotIn("在 Teams 中私聊 EnGenie，发送下方命令绑定账号", page)
            code = self.generate()
            row = TeamsChatLink.objects.get()
            self.assertEqual((str(row.tenant_id), str(row.app_id)), (str(OWNER_CHANNEL), ACCOUNT))
            self.assertEqual(consume(code, str(OWNER_CHANNEL), ACCOUNT, SENDER), self.owner)
            self.assertTrue(profile_context(self.owner)["teams_chat_linked"])
            with override_settings(TEAMS_OWNER_NAME="Genie"):
                self.assertEqual(profile_context(self.owner)["teams_chat_trigger"], "Genie")

    def test_another_signed_in_account_inherits_nothing_and_the_marker_alone_is_no_channel(self):
        code = self.generate()
        self.assertEqual(consume(code, str(OWNER_CHANNEL), ACCOUNT, SENDER), self.owner)
        self.assertEqual(linked_user(str(OWNER_CHANNEL), ACCOUNT, SENDER), self.owner)
        with patch("kb.teams_signin.identity_file", return_value={**SIGNED, "object_id": NEXT_ACCOUNT}):
            self.assertIsNone(linked_user(str(OWNER_CHANNEL), ACCOUNT, SENDER))
            self.assertIsNone(linked_user(str(OWNER_CHANNEL), NEXT_ACCOUNT, SENDER))
            context = profile_context(self.owner)
            self.assertEqual((context["teams_chat_enabled"], context["teams_chat_linked"], context["teams_chat_partial"]),
                             (True, False, False))
            with self.assertRaises(ValueError):
                consume(code, str(OWNER_CHANNEL), ACCOUNT, SENDER)
        self.assertEqual(linked_user(str(OWNER_CHANNEL), ACCOUNT, SENDER), self.owner)   # the first account is back
        with patch("kb.teams_signin.identity_file", return_value={"account": SIGNED["account"], "name": "Site Owner"}), \
                override_settings(TEAMS_APP_ID=""):
            self.assertFalse(profile_context(self.owner)["teams_chat_enabled"])
            self.assertEqual(self.client.post(self.url, {"action": "generate"}).status_code, 404)
            self.assertIsNone(linked_user(str(OWNER_CHANNEL), ACCOUNT, SENDER))

