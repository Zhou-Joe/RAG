"""Personal Teams API with real device-login workers and a local CLI stand-in. No Microsoft access."""
import json
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import NAMESPACE_OID, uuid5

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from kb import teams_signin as signin
from kb.tests import teams_fake_cli
from .models import PersonalTeamsConnection

GROUP = "19:ops-alerts@thread.v2"
DIRECT = "19:a_b@unq.gbl.spaces"
ALICE = "alice@example.com"
BOB = "bob@example.com"


class PersonalTeamsApiTests(TransactionTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, FAKE_TEAMS_DIR=str(self.root)))
        self.enterContext(override_settings(
            TEAMS_CLI=teams_fake_cli.__file__, TEAMS_OWNER_HOME=self.root / "home",
            TEAMS_OWNER_STATE=self.root / "state", TEAMS_OWNER_EMAIL="site@example.com",
            TEAMS_OWNER_NAME="EnGenie", TEAMS_TENANT_ID="", TEAMS_APP_ID=""))
        self.api = reverse("accounts:teams_personal_api")
        self.page = reverse("accounts:teams_personal")
        self.alice = get_user_model().objects.create_user("alice")
        self.bob = get_user_model().objects.create_user("bob")
        self.a, self.b = Client(), Client()
        self.a.force_login(self.alice)
        self.b.force_login(self.bob)
        # End any unfinished device-login workers before the CLI overrides are removed.
        self.addCleanup(PersonalTeamsConnection.objects.filter(user__in=[self.alice, self.bob]).delete)

    def start(self, client, user, **extra):
        response = client.post(self.api, {"action": "start", **extra})
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        code = response.json()["signin"]["user_code"]
        self.assertTrue(code)
        self.assertEqual(client.get(self.api).json()["signin"]["user_code"], code)
        return PersonalTeamsConnection.objects.get(user=user), code

    def approve(self, client, conn, account, expected=200):
        staged = self.root / "next"
        staged.write_text(account, encoding="utf-8")
        staged.replace(self.root / "approve")
        with signin.personal_session(conn.session_key):
            result = signin.wait(15)
            self.assertTrue(result and result["ok"], result)
        response = client.get(self.api)
        self.assertEqual(response.status_code, expected)
        if expected == 200:
            self.assertTrue(response.json()["signed_in"])
            self.assertEqual(response.json()["account"], account)
            conn.refresh_from_db()
            self.assertEqual(conn.object_id, uuid5(NAMESPACE_OID, account))
        return response

    def test_member_page_and_api_require_login_but_not_staff(self):
        self.assertEqual(self.client.get(self.page).status_code, 302)
        self.assertEqual(self.client.get(self.api).status_code, 302)
        self.assertEqual(self.client.post(self.api, {"action": "start"}).status_code, 302)
        self.assertFalse(self.alice.is_staff)
        self.assertContains(self.a.get(self.page), self.api)
        self.assertFalse(self.a.get(self.api).json()["signed_in"])
        self.assertEqual(self.a.post(self.api, {"action": "list"}).status_code, 409)
        self.assertFalse(PersonalTeamsConnection.objects.exists())

    def test_device_codes_identities_chats_and_logout_are_scoped_to_the_logged_in_user(self):
        a, code = self.start(self.a, self.alice, user_id=self.bob.pk, account=BOB)
        spoof = {"user_id": self.alice.pk, "session_key": str(a.session_key), "account": ALICE,
                 "object_id": str(uuid5(NAMESPACE_OID, ALICE))}
        other = self.b.get(self.api, spoof)
        self.assertIsNone(other.json()["signin"])
        self.assertNotContains(other, code)
        self.approve(self.a, a, ALICE)
        self.assertNotContains(self.b.get(self.api, spoof), ALICE)
        self.assertEqual(self.a.post(self.api, {"action": "chats", "chats": GROUP}).json()["chats"], [GROUP])
        b, code = self.start(self.b, self.bob, **spoof)
        self.assertNotEqual(b.session_key, a.session_key)
        self.assertNotContains(self.a.get(self.api), code)
        status = self.approve(self.b, b, BOB)
        for private in (ALICE, GROUP, code, str(a.session_key), str(b.session_key), "site@example.com"):
            self.assertNotContains(status, private)
        self.assertEqual(self.b.post(self.api, {"action": "chats", "chats": DIRECT, **spoof}).json()["chats"], [DIRECT])
        self.assertFalse(self.b.post(self.api, {"action": "signout", **spoof}).json()["signed_in"])
        self.assertFalse(PersonalTeamsConnection.objects.filter(user=self.bob).exists())
        with signin.personal_session(b.session_key):
            self.assertFalse(signin.identity_file())
            self.assertFalse((signin.home() / ".aix").exists())
        self.assertEqual(self.a.get(self.api).json()["chats"], [GROUP])
        with signin.personal_session(a.session_key):
            self.assertEqual(signin.identity(fresh=True)["account"], ALICE)

    def test_list_and_parallel_checks_run_from_the_personal_cli_home(self):
        conn, _ = self.start(self.a, self.alice)
        self.approve(self.a, conn, ALICE)
        choices = self.a.post(self.api, {"action": "list"}).json()["recent"]
        self.assertEqual([row["id"] for row in choices], [GROUP, DIRECT])
        save = self.a.post(self.api, {"action": "chats", "chats": f"{GROUP}\n{DIRECT}\n{GROUP}"})
        self.assertEqual(save.json()["chats"], [GROUP, DIRECT])
        self.assertEqual(self.a.post(self.api, {"action": "chats", "chats": "bad id"}).status_code, 400)
        (self.root / "messages.json").write_text(json.dumps({GROUP: [{"id": "1"}]}), encoding="utf-8")
        result = self.a.post(self.api, {"action": "check", "chats": DIRECT})
        self.assertEqual(result.json()["unreadable"], [DIRECT])
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text(encoding="utf-8").splitlines()]
        homes = [call["home"] for call in calls if call["argv"][1:3] in (["chat", "list"], ["message", "list"])]
        with signin.personal_session(conn.session_key):
            self.assertEqual(homes, [str(signin.home())] * 3)
        conn.refresh_from_db()
        cursor = conn.cursors[GROUP]
        self.a.post(self.api, {"action": "chats", "chats": GROUP})
        conn.refresh_from_db()
        self.assertEqual(conn.cursors, {GROUP: cursor})

    @override_settings(TEAMS_OWNER_EMAIL="")
    def test_worker_replies_as_the_caller_and_skips_replays_after_restart(self):
        conn, _ = self.start(self.a, self.alice)
        self.approve(self.a, conn, ALICE)
        self.a.post(self.api, {"action": "chats", "chats": GROUP})
        conn.refresh_from_db()
        start = int(conn.cursors[GROUP])
        sender = "8:orgid:" + str(conn.object_id)
        messages = [
            {"id": str(start - 1), "content": "Hi EnGenie old", "senderId": sender},
            {"id": str(start + 1), "content": "EnGenie ordinary mention", "senderId": sender},
            {"id": str(start + 2), "content": "Hi EnGenie status", "senderId": sender, "fromMe": True},
        ]
        (self.root / "messages.json").write_text(json.dumps({GROUP: messages}))
        with patch("kb.teams_chat._answer", new_callable=AsyncMock, return_value=("answer", [])) as answer:
            for _ in range(2):
                call_command("run_teams_personal", "--once", stdout=StringIO())
            answer.assert_awaited_once()
            self.assertEqual(answer.await_args.args[1]["user_id"], self.alice.pk)
            self.assertEqual(answer.await_args.args[1]["question"], "status")
        sent = [json.loads(line) for line in (self.root / "sent.jsonl").read_text().splitlines()]
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["flags"]["--chat-id"], GROUP)
        self.assertEqual(sent[0]["flags"]["--content"], "EnGenie：answer")
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        with signin.personal_session(conn.session_key):
            self.assertEqual({row["home"] for row in calls}, {str(signin.home())})

    def test_duplicate_microsoft_identity_revokes_only_the_new_session(self):
        original, _ = self.start(self.a, self.alice)
        self.approve(self.a, original, ALICE)
        duplicate, _ = self.start(self.b, self.bob)
        self.approve(self.b, duplicate, ALICE, expected=409)
        self.assertFalse(PersonalTeamsConnection.objects.filter(user=self.bob).exists())
        with signin.personal_session(duplicate.session_key):
            self.assertFalse(signin.identity_file())
            self.assertFalse((signin.home() / ".aix").exists())
        self.assertEqual(self.a.get(self.api).json()["account"], ALICE)

    def test_expired_login_can_be_replaced_after_disconnect(self):
        old, _ = self.start(self.a, self.alice)
        self.approve(self.a, old, ALICE)
        with signin.personal_session(old.session_key):
            (signin.home() / ".aix" / "fake-session.json").unlink()
        self.assertEqual(self.a.post(self.api, {"action": "list"}).status_code, 409)
        self.assertFalse(self.a.get(self.api).json()["signed_in"])
        self.a.post(self.api, {"action": "signout"})
        new, _ = self.start(self.a, self.alice)
        self.assertNotEqual(old.session_key, new.session_key)
        self.approve(self.a, new, BOB)
