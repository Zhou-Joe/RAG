"""The site page of the owner channel: site admins only, never cached, the sign-in code only in the answer."""
import json
import shutil
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.teams_link import profile_context
from kb import teams_owner, teams_signin, teams_owner_views

OWNER = "site-owner@example.com"
STATE = {"installed": True, "version": "teams 0.53.0", "signed_in": False, "account": None, "name": None,
         "object_id": None, "owner": OWNER, "signin": None}
WAITING = {"user_code": "F5BCA5AB9", "verification_uri": "https://login.microsoft.com/device",
           "expires_at": "2026-12-12T08:30:00Z", "expires_in": 300, "message": "打开页面，输入登录码"}
RECENT = [{"id": "19:ops@thread.v2", "name": "Ops alerts", "type": "group"}]


class OwnerPageTests(TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="teams-owner-page-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        setting = override_settings(TEAMS_OWNER_EMAIL=OWNER, TEAMS_OWNER_STATE=self.root)
        setting.enable()
        self.addCleanup(setting.disable)
        self.admin = get_user_model().objects.create_user("site-admin", is_staff=True)
        self.client.force_login(self.admin)
        self.page, self.api = reverse("kb:teams_owner"), reverse("kb:teams_owner_api")
        state = patch.object(teams_owner_views.teams_signin, "status", return_value=dict(STATE))
        self.status = state.start()
        self.addCleanup(state.stop)
        # Nobody has signed in on this machine's own data folder: the tests say so themselves.
        signed = patch("kb.teams_signin.identity_file", return_value={})
        signed.start()
        self.addCleanup(signed.stop)

    def post(self, **fields):
        return self.client.post(self.api, fields)

    def test_the_account_itself_is_linked_to_the_admin_who_asks_for_it(self):
        self.assertEqual(self.post(action="bind").status_code, 409)   # nobody signed in: nothing to link to
        self.assertEqual(self.client.get(self.api).json()["bound"], "")
        account = {"account": OWNER, "name": "Site Owner", "object_id": str(uuid4())}
        with patch("kb.teams_signin.identity_file", return_value=account):
            body = self.post(action="bind").json()
            self.assertEqual(body["bound"], "site-admin")
            self.assertEqual(self.client.get(self.api).json()["bound"], "site-admin")
            self.assertTrue(profile_context(self.admin)["teams_chat_linked"])
            self.client.force_login(get_user_model().objects.create_user("other-admin", is_staff=True))
            response = self.post(action="bind")
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["bound"], "site-admin")

    def test_only_site_admins_reach_the_page_and_nothing_is_cached(self):
        # The staff check of every site page: whoever fails it is sent to the sign-in page.
        self.assertEqual(Client().get(self.page).status_code, 302)
        self.assertEqual(Client().get(self.api).status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("reader"))
        self.assertEqual(self.client.get(self.page).status_code, 302)
        self.assertEqual(self.client.get(self.api).status_code, 302)
        self.assertEqual(self.post(action="start").status_code, 302)
        self.assertEqual(self.post(action="chats", chats="19:a@thread.v2").status_code, 302)
        self.status.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])
        self.client.force_login(self.admin)
        page = self.client.get(self.page)
        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page.headers["Cache-Control"])
        self.assertContains(page, 'data-api="' + reverse("kb:teams_owner_api") + '"')
        self.assertContains(page, reverse("kb:settings"))
        self.assertIn("no-store", self.client.get(self.api).headers["Cache-Control"])

    def test_the_state_is_read_without_changing_anything(self):
        self.assertEqual(self.client.get(self.api).json(), {**STATE, "last": None, "chats": [], "bound": ""})
        self.status.assert_called_with()
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertIsNone(teams_signin.last_result())

    def test_signing_in_out_and_listing_chats_go_through_the_sign_in_module(self):
        with patch.object(teams_owner_views.teams_signin, "start", return_value=dict(WAITING)) as start:
            body = self.post(action="start").json()
        start.assert_called_once_with()
        self.assertEqual(body["signin"], WAITING)
        self.assertEqual((body["owner"], body["signed_in"]), (OWNER, False))
        with patch.object(teams_owner_views.teams_signin, "sign_out") as out:
            self.assertEqual(self.post(action="signout").json()["chats"], [])
        out.assert_called_once_with()
        with patch.object(teams_owner_views.teams_signin, "list_chats", return_value=RECENT) as listed:
            self.assertEqual(self.post(action="list").json()["recent"], RECENT)
        listed.assert_called_once_with()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_the_list_of_chats_to_watch_is_checked_before_it_is_saved(self):
        body = self.post(action="chats", chats="19:a@thread.v2\n19:b@unq.gbl.spaces").json()
        self.assertEqual(body["chats"], ["19:a@thread.v2", "19:b@unq.gbl.spaces"])
        self.assertEqual(json.loads((self.root / "chats.json").read_text(encoding="utf-8")), body["chats"])
        self.assertEqual(self.client.get(self.api).json()["chats"], body["chats"])
        for bad in ("hello", "19:x " * 51):
            with self.subTest(bad=bad[:24]):
                response = self.post(action="chats", chats=bad)
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["message"])
        self.assertEqual(self.client.get(self.api).json()["chats"], body["chats"])

    def test_the_check_names_the_watched_chats_that_cannot_be_read(self):
        teams_owner_views.save_chats("19:good@thread.v2\n19:bad@thread.v2")
        with patch.object(teams_owner, "Teams") as cli:
            cli.return_value.run.side_effect = lambda *args, **kwargs: [] if "bad" in args[2] else [{"id": "1"}]
            body = self.post(action="check").json()
        self.assertEqual(body["unreadable"], ["19:bad@thread.v2"])
        self.assertEqual(body["chats"], ["19:good@thread.v2", "19:bad@thread.v2"])

    def test_failures_are_one_sentence_answers(self):
        with patch.object(teams_owner_views.teams_signin, "start", side_effect=teams_signin.SignInError(teams_signin.MISSING)):
            response = self.post(action="start")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["message"], teams_signin.MISSING)
        self.assertEqual(response.json()["owner"], OWNER)
        self.assertEqual(self.post(action="unknown").status_code, 400)
        self.assertEqual(self.post().status_code, 400)
        self.assertEqual(self.client.put(self.api).status_code, 405)
