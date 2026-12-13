"""Exercise personal Teams polling, including the permission checks on the async worker thread."""
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import PersonalTeamsConnection, TeamsChatLink
from accounts.teams_link import OWNER_CHANNEL
from kb import teams_owner, teams_signin
from kb.models import KnowledgeBase
from kb.teams_personal import PersonalChannel
from kb.tests.test_teams_owner import FakeTeams, GROUP, IDENTITY, SIGN

OTHER = "19:other@thread.v2"


@override_settings(TEAMS_OWNER_NAME="EnGenie", TEAMS_OWNER_CHATS="", TEAMS_OWNER_EMAIL="", TEAMS_GROUP_KBS=())
class PersonalChannelTests(TransactionTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(TEAMS_OWNER_HOME=self.root / "home", TEAMS_OWNER_STATE=self.root / "state"))
        self.answer = self.enterContext(patch("kb.teams_chat._answer", new_callable=AsyncMock))
        self.answer.return_value = "答复", []

    def connect(self, name):
        user = get_user_model().objects.create_user(name)
        KnowledgeBase.objects.create(name=name, slug=name, visibility="individual", created_by=user)
        connection = PersonalTeamsConnection.objects.create(
            user=user, object_id=uuid4(), account=f"{name}@example.com", linked_at=timezone.now(), chats=[GROUP])
        channel = PersonalChannel(connection, teams=FakeTeams())
        self.addCleanup(channel.loop.close)
        return channel, connection

    def poll(self, channel, connection=None):
        identity = IDENTITY if connection is None else {
            "account": connection.account, "name": connection.user.username, "object_id": str(connection.object_id)}
        clock = SimpleNamespace(time=lambda: channel.teams.now / 1000, monotonic=time.monotonic, sleep=time.sleep)
        with patch.object(teams_owner, "time", clock), \
                patch.object(teams_signin, "identity", return_value=identity), \
                patch.object(teams_signin, "identity_file", return_value=identity):
            return channel.poll_once()

    def test_only_own_new_questions_in_watched_chats_and_no_reply_loop(self):
        channel, conn = self.connect("alice")
        teams, sender = channel.teams, str(conn.object_id)
        teams.say(GROUP, "Hi EnGenie old", sender=sender, mine=True)
        self.assertEqual(self.poll(channel, conn), 0)
        teams.say(OTHER, "Hi EnGenie unwatched", sender=sender, mine=True)
        teams.say(GROUP, "Hi EnGenie colleague")
        teams.say(GROUP, "Hi EnGenie wrong sender", mine=True)
        teams.say(GROUP, "normal conversation", sender=sender, mine=True)
        self.assertEqual(self.poll(channel, conn), 0)
        self.answer.assert_not_awaited()
        self.assertEqual(teams.sent(), [])
        teams.say(GROUP, "hi engenie, 订单状态", sender=sender, mine=True)
        self.assertEqual(self.poll(channel, conn), 1)
        self.assertEqual(teams.calls[0][:3], ("send", GROUP, SIGN + "答复"))
        teams.say(GROUP, teams.sent()[0], sender=sender, mine=True)
        self.assertEqual(self.poll(channel, conn), 0)
        self.answer.assert_awaited_once()
        self.assertEqual(self.answer.await_args.args[1]["question"], "订单状态")
        self.assertEqual(teams.sent(), [SIGN + "答复"])

    def test_two_people_in_one_group_keep_separate_kbs_memory_and_history(self):
        alice, a = self.connect("alice")
        bob, b = self.connect("bob")
        for channel, conn in ((alice, a), (bob, b)):
            self.assertEqual(self.poll(channel, conn), 0)
            channel.teams.say(GROUP, "Hi EnGenie A", sender=str(a.object_id), mine=conn == a)
            channel.teams.say(GROUP, "Hi EnGenie B", sender=str(b.object_id), mine=conn == b)
            self.assertEqual(self.poll(channel, conn), 1)
        first, second = (call.args for call in self.answer.await_args_list)
        self.assertNotEqual(first[0], second[0])
        for (_, cfg), conn, text in ((first, a, "A"), (second, b, "B")):
            self.assertEqual((cfg["user_id"], cfg["allowed_kb_slugs"]), (conn.user_id, [conn.user.username]))
            self.assertEqual((cfg["question"], cfg["memory_input"], cfg["published_history"]), (text, text, []))
            self.assertTrue(cfg["use_personal_memory"] and cfg["memory_external"])
            self.assertEqual(cfg["llm"]["teams_memory"], "asker")
        alice.teams.say(GROUP, "Hi EnGenie follow up", sender=str(a.object_id), mine=True)
        self.assertEqual(self.poll(alice, a), 1)
        self.assertEqual(self.answer.await_args.args[1]["published_history"], [("human", "A"), ("ai", "答复")])

    def test_removing_watch_during_generation_prevents_posting(self):
        channel, conn = self.connect("alice")
        self.poll(channel, conn)

        async def unwatch(*args):
            await sync_to_async(PersonalTeamsConnection.objects.filter(pk=conn.pk).update)(chats=[])
            return "previously authorized", []

        self.answer.side_effect = unwatch
        channel.teams.say(GROUP, "Hi EnGenie report", sender=str(conn.object_id), mine=True)
        self.poll(channel, conn)
        self.answer.assert_awaited_once()
        conn.refresh_from_db()
        self.assertEqual(conn.chats, [])
        self.assertEqual(channel.teams.sent(), [])

    def test_signout_during_generation_stops_post_and_an_old_worker_cannot_resume(self):
        channel, conn = self.connect("alice")
        self.poll(channel, conn)

        async def signout(*args):
            await sync_to_async(PersonalTeamsConnection.objects.filter(pk=conn.pk).delete)()
            return "previously authorized", []

        self.answer.side_effect = signout
        channel.teams.say(GROUP, "Hi EnGenie report", sender=str(conn.object_id), mine=True)
        self.assertEqual(self.poll(channel, conn), 0)
        self.answer.assert_awaited_once()
        self.assertEqual(channel.teams.sent(), [])
        channel.teams.say(GROUP, "Hi EnGenie again", sender=str(conn.object_id), mine=True)
        self.assertEqual(self.poll(channel, conn), 0)
        self.answer.assert_awaited_once()

    def test_mismatched_microsoft_identity_or_inactive_account_cannot_read_a_chat(self):
        channel, conn = self.connect("alice")
        self.poll(channel, conn)
        with patch.object(channel.teams, "messages_since") as read:
            self.assertEqual(self.poll(channel), 0)
            conn.user.is_active = False
            conn.user.save(update_fields=["is_active"])
            self.assertEqual(self.poll(channel, conn), 0)
            read.assert_not_called()

    def test_shared_channel_defers_only_in_the_personally_watched_chat(self):
        _, conn = self.connect("alice")
        TeamsChatLink.objects.create(user=conn.user, tenant_id=OWNER_CHANNEL, app_id=IDENTITY["object_id"],
                                     object_id=conn.object_id, linked_at=timezone.now())
        state = self.root / "shared"
        teams_owner.save_chats(f"{GROUP}\n{OTHER}", state)
        shared = teams_owner.Channel(teams=FakeTeams(), state_dir=state)
        self.addCleanup(shared.loop.close)
        with patch("accounts.teams_link._signed_owner", return_value=IDENTITY):
            self.assertEqual(self.poll(shared), 0)
            shared.teams.say(GROUP, "Hi EnGenie personal", sender=str(conn.object_id))
            shared.teams.say(OTHER, "Hi EnGenie shared", sender=str(conn.object_id))
            self.assertEqual(self.poll(shared), 1)
        self.answer.assert_awaited_once()
        self.assertEqual(self.answer.await_args.args[1]["question"], "shared")
        self.assertEqual(shared.teams.sent(), [SIGN + "答复"])
        self.assertEqual(shared.teams.calls[0][1], OTHER)
