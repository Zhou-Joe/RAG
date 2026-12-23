"""End-to-end private inbox and delivery tests with no real messages or model traffic."""
import asyncio
import errno
import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import WeChatConnection
from kb import wechat, wechat_ilink as ilink
from kb.models import KnowledgeBase, SiteConfig
from kb.wechat_connection import State, seal, set_enabled, unseal


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatWorkerTests(TransactionTestCase):
    def setUp(self):
        SiteConfig.objects.create(wechat_enabled=True)
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=Path(root)))
        self.receive = self.enterContext(patch.object(ilink, "get_updates", new_callable=AsyncMock))
        self.send = self.enterContext(patch.object(ilink, "send_text"))
        self.model = self.enterContext(patch("kb.teams_chat._answer", new_callable=AsyncMock))
        self.model.return_value = ("测试答复", [])
        self.link = self.connect("alice")

    @staticmethod
    def connect(name):
        user = get_user_model().objects.create_user(name)
        KnowledgeBase.objects.create(name=name, slug=name, visibility="individual", created_by=user)
        link = WeChatConnection(user=user, state=State.CONNECTED, linked_at=timezone.now(),
                                peer_id=f"{name}@im.wechat", bot_id=f"{name}@im.bot")
        link.encrypted_config = seal(link, {"bot": link.bot_id, "peer": link.peer_id, "token": name + "-token",
                                            "base": ilink.DEFAULT_BASE_URL, "cursor": ""}, create=True)
        link.save()
        return link

    def message(self, text="Hi EnGenie 我的报告", mid=9223372036854775807, **extra):
        return {"message_type": 1, "message_state": 2, "message_id": mid,
                "from_user_id": self.link.peer_id, "to_user_id": self.link.bot_id,
                "item_list": [{"type": 1, "text_item": {"text": text}}],
                "context_token": "private-context", **extra}

    def batch(self, *messages):
        self.receive.return_value = {"get_updates_buf": "opaque-cursor", "msgs": list(messages)}

    def once(self):
        call_command("run_wechat", "--once", stdout=StringIO())

    def test_restart_retains_cursor_and_does_not_repeat_an_answer(self):
        self.batch(self.message(), self.message())
        self.once()
        self.once()
        self.assertEqual(self.receive.await_args.args[2], "opaque-cursor")
        self.link.refresh_from_db()
        self.assertIsNotNone(self.link.last_seen)
        self.assertIsNone(self.link.lease_owner)
        self.assertEqual(len(self.link.seen), 1)
        self.assertEqual(unseal(self.link)["cursor"], "opaque-cursor")
        row = json.dumps(WeChatConnection.objects.values().get(), default=str, ensure_ascii=False)
        for value in ("opaque-cursor", "private-context", "我的报告", "测试答复", "alice-token"):
            self.assertNotIn(value, row)
        self.model.assert_awaited_once()
        config = self.model.await_args.args[1]
        self.assertEqual(config["question"], "我的报告")
        self.assertEqual(config["allowed_kb_slugs"], ["alice"])
        self.assertTrue(config["use_personal_memory"])
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[:5], ("alice-token", ilink.DEFAULT_BASE_URL, self.link.peer_id,
                                                      "private-context", "测试答复"))

    def test_only_accepts_new_direct_questions_from_bound_account(self):
        self.batch(None, [], self.message(group_id="group"), self.message(from_user_id="bob@im.wechat"),
                   self.message(message_type=2), self.message(to_user_id="other@im.bot"), self.message(message_state=1),
                   self.message(context_token=""), self.message(create_time_ms=1), self.message(mid=None),
                   self.message(item_list=[]), self.message(create_time_ms="invalid"))
        self.once()
        self.model.assert_not_awaited()
        self.send.assert_not_called()
        self.link.refresh_from_db()
        self.assertEqual(unseal(self.link)["cursor"], "opaque-cursor")

    def test_accounts_poll_concurrently_but_route_same_message_id_independently(self):
        other = self.connect("bob")

        async def updates(token, *args, **kwargs):
            link = self.link if token == "alice-token" else other
            return {"msgs": [self.message(from_user_id=link.peer_id, to_user_id=link.bot_id,
                                           context_token=str(link.user_id))]}

        self.receive.side_effect = updates
        self.once()
        self.assertCountEqual([args.args[1]["allowed_kb_slugs"] for args in self.model.await_args_list],
                              [["alice"], ["bob"]])
        self.assertCountEqual([(call.args[0], call.args[2], call.args[3]) for call in self.send.call_args_list],
                              [("alice-token", self.link.peer_id, str(self.link.user_id)),
                               ("bob-token", other.peer_id, str(other.user_id))])

    def test_no_delivery_after_disconnect_while_generating(self):
        async def disconnect(*args):
            await WeChatConnection.objects.filter(pk=self.link.pk).adelete()
            return "private", []

        self.batch(self.message())
        self.model.side_effect = disconnect
        self.once()
        self.model.assert_awaited_once()
        self.send.assert_not_called()
        self.assertFalse(WeChatConnection.objects.exists())

    def test_rejects_wrong_key_session_or_account_and_does_not_expose_credentials(self):
        other = self.connect("bob")
        WeChatConnection.objects.filter(pk=other.pk).update(encrypted_config=self.link.encrypted_config)
        self.link.user.is_active = False
        self.link.user.save()
        self.once()
        other.refresh_from_db()
        self.assertEqual(other.state, State.INVALID)
        self.assertEqual(other.encrypted_config, "")
        self.receive.assert_not_awaited()

    def test_no_model_for_help_or_non_text_and_answers_split_in_order(self):
        self.batch(self.message("/help", mid=1), self.message(mid=2, item_list=[{"type": 2}]),
                   self.message("给我详细信息", mid=3))
        answer = "长" * 4000 + "\n末尾"
        self.model.return_value = (answer, [])
        self.once()
        self.model.assert_awaited_once()
        texts = [call.args[4] for call in self.send.call_args_list]
        self.assertIn("/new", texts[0])
        self.assertEqual(texts[1], wechat.TEXT_ONLY)
        self.assertEqual("".join(texts[2:]), answer)
        self.assertEqual(len({call.args[5] for call in self.send.call_args_list}), len(texts))

    def test_outage_preserves_link_expiry_invalidates_and_wipes_token(self):
        self.receive.side_effect = ilink.ILinkError("simulated")
        self.once()
        self.link.refresh_from_db()
        self.assertEqual((self.link.state, self.link.last_error), ("connected", "network"))
        self.receive.side_effect = ilink.SessionExpired("simulated")
        self.once()
        self.link.refresh_from_db()
        self.assertEqual((self.link.state, self.link.last_error), ("invalid", "expired"))
        self.assertIsNone(self.link.peer_id)
        self.assertIsNone(self.link.bot_id)
        self.assertFalse(self.link.encrypted_config)
        self.once()
        self.assertEqual(self.receive.await_count, 2)

    def test_file_exhaustion_keeps_binding_and_resumes_from_the_same_cursor(self):
        self.batch(self.message())
        self.once()
        self.link.refresh_from_db()
        before = self.link.encrypted_config, self.link.seen, self.link.peer_id
        with patch.object(Path, "read_bytes", side_effect=OSError(errno.EMFILE, "too many open files")):
            self.once()
        self.link.refresh_from_db()
        self.assertEqual((self.link.state, self.link.last_error), ("connected", "storage"))
        self.assertEqual((self.link.encrypted_config, self.link.seen, self.link.peer_id), before)
        self.assertEqual(self.receive.await_count, 1)
        self.once()
        self.link.refresh_from_db()
        self.assertEqual(self.receive.await_args.args[2], "opaque-cursor")
        self.assertEqual(self.link.last_error, "")
        self.send.assert_called_once()

    def test_file_limit_respects_hard_cap_and_existing_higher_limits(self):
        from kb.management.commands.run_wechat import _ensure_file_limit
        from unittest.mock import Mock

        resource = Mock(RLIM_INFINITY=-1, RLIMIT_NOFILE=8)
        with patch.dict("sys.modules", resource=resource):
            for soft, hard, target in ((256, -1, 4096), (256, 1024, 1024), (8192, -1, 8192), (-1, -1, -1)):
                with self.subTest(soft=soft, hard=hard):
                    resource.reset_mock()
                    resource.getrlimit.return_value = soft, hard
                    self.assertEqual(_ensure_file_limit(), target)
                    if soft == target:
                        resource.setrlimit.assert_not_called()
                    else:
                        resource.setrlimit.assert_called_once_with(8, (target, hard))

    def test_second_worker_cannot_steal_a_lease_and_uncertain_send_is_not_repeated(self):
        self.batch(self.message())
        owner = uuid4()
        WeChatConnection.objects.update(lease_owner=owner, lease_until=timezone.now() + timedelta(seconds=30))
        self.once()
        self.receive.assert_not_awaited()
        self.assertEqual(WeChatConnection.objects.get().lease_owner, owner)
        WeChatConnection.objects.update(lease_until=timezone.now() - timedelta(seconds=1))
        self.send.side_effect = ilink.ILinkError("simulated")
        self.once()
        self.once()
        self.assertEqual(WeChatConnection.objects.get().last_error, "send")
        self.model.assert_awaited_once()
        self.send.assert_called_once()

    async def test_continuous_receiver_cancels_idle_request_and_releases_lease_on_shutdown(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def idle(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        self.receive.side_effect = idle
        running = asyncio.create_task(wechat.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=4)
            self.assertTrue(await WeChatConnection.objects.filter(lease_owner__isnull=False).aexists())
        finally:
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
        self.assertTrue(closed.is_set())
        self.assertFalse(await WeChatConnection.objects.filter(lease_owner__isnull=False).aexists())
        self.send.assert_not_called()

    async def test_idle_receiver_can_resume_and_pause_with_site_switch(self):
        await sync_to_async(set_enabled)(False)
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def waiting(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.receive.side_effect = waiting
        with patch.object(wechat, "DISCOVERY_INTERVAL", 0.05):
            worker = asyncio.create_task(wechat.run())
            try:
                await asyncio.sleep(0.15)
                self.receive.assert_not_awaited()
                await sync_to_async(set_enabled)(True)
                await asyncio.wait_for(started.wait(), timeout=4)
                await sync_to_async(set_enabled)(False)
                await asyncio.wait_for(cancelled.wait(), timeout=4)
                self.assertFalse(worker.done())
                self.send.assert_not_called()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    def test_disabled_site_pauses_existing_users_and_skips_old_messages_on_resume(self):
        set_enabled(False)
        self.once()
        self.receive.assert_not_awaited()
        set_enabled(True)
        since = SiteConfig.get().wechat_enabled_since
        cutoff = int(since.timestamp() * 1000)
        self.batch(self.message(mid=1, create_time_ms=cutoff - 1),
                   self.message(mid=2, create_time_ms=cutoff + 1))
        self.once()
        self.model.assert_awaited_once()
        self.send.assert_called_once()

    def test_site_toggle_during_generation_invalidates_inflight_lease(self):
        async def generate(*args, **kwargs):
            await sync_to_async(set_enabled)(False)
            await sync_to_async(set_enabled)(True)
            return "过期回复", []

        self.model.side_effect = generate
        self.batch(self.message())
        self.once()
        self.model.assert_awaited_once()
        self.send.assert_not_called()
        self.link.refresh_from_db()
        self.assertIsNone(self.link.lease_owner)
        self.assertIsNone(self.link.last_seen)

    def test_disabled_site_and_configuration_check_do_not_poll(self):
        call_command("run_wechat", "--check-config", stdout=StringIO())
        with override_settings(LOCAL_ONLY=True):
            self.once()
        self.receive.assert_not_awaited()
        self.send.assert_not_called()
