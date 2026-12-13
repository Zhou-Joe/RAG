"""Exercise iLink chat isolation without contacting WeChat or a model service."""
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from langchain.agents import create_agent
from langchain_core.messages import AIMessage

from accounts.models import WeChatConnection
from kb import personal_services, teams_chat
from kb.models import KnowledgeBase, PersonalMemoryEntry, SiteConfig
from kb.personal_memory import edit_entries
from kb.tests.test_conversation_context import ConversationModel, call
from kb.wechat_chat import HELP, WeChatChat


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatChatTests(TransactionTestCase):
    def connect(self, name):
        user = get_user_model().objects.create_user(name)
        KnowledgeBase.objects.create(name=name, slug=name, visibility="individual", created_by=user)
        return WeChatConnection.objects.create(user=user, state="connected", linked_at=timezone.now(),
                                               bot_id=name + "@bot", peer_id=name + "@im.wechat")

    def setUp(self):
        SiteConfig.objects.create(wechat_enabled=True)
        self.first = self.connect("first")
        self.second = self.connect("second")
        self.chat = WeChatChat()

    async def test_disabled_site_denies_direct_chat_and_local_commands(self):
        await SiteConfig.objects.aupdate(wechat_enabled=False)
        self.assertIsNone(await self.ask("/help"))
        with patch("kb.teams_chat._answer", new_callable=AsyncMock) as answer:
            self.assertIsNone(await self.ask("我的报告"))
            answer.assert_not_awaited()

    async def ask(self, text, conn=None, mid=None):
        conn = conn or self.first
        return await self.chat(conn.session_key, conn.peer_id, mid or str(uuid4()), text)

    @patch("kb.teams_chat._answer", new_callable=AsyncMock)
    async def test_only_bound_peer_can_ask_or_clear_context(self, answer):
        key, peer = self.first.session_key, self.first.peer_id
        for sender, session, message in [(self.second.peer_id, key, "wrong peer"), (peer, uuid4(), "/help"),
                                         (peer, "bad", "wrong session"), (peer, key, ""), ("", key, "/new")]:
            self.assertIsNone(await self.chat(session, sender, 1, message))
        self.assertIsNone(await self.chat(key, peer, None, "no message id"))
        await get_user_model().objects.filter(pk=self.first.user_id).aupdate(is_active=False)
        self.assertIsNone(await self.ask("/help"))
        self.assertIsNone(await self.ask("question"))
        answer.assert_not_awaited()

    @patch("kb.teams_chat._answer", new_callable=AsyncMock)
    async def test_private_threads_commands_and_no_cross_platform_pairing(self, answer):
        answer.return_value = "答复", []
        with patch("accounts.teams_link.consume") as consume:
            for text in ("Hi EnGenie", "/help", "Hi EnGenie /help", "/link 123", "link ABCDEF01234567890123"):
                self.assertEqual(await self.ask(text), HELP)
            consume.assert_not_called()
        answer.assert_not_awaited()
        self.assertEqual(await self.ask("hi engenie，订单状态", mid=123), "答复")
        self.assertIsNone(await self.ask("repeat", mid="123"))
        self.assertEqual(await self.ask("问题", self.second, "123"), "答复")
        first, second = (invocation.args for invocation in answer.await_args_list)
        self.assertNotEqual(first[0], second[0])
        for (thread, cfg), link, question in ((first, self.first, "订单状态"), (second, self.second, "问题")):
            self.assertTrue(thread.startswith("wechat-"))
            self.assertNotIn(link.peer_id, thread)
            self.assertEqual(cfg["user_id"], link.user_id)
            self.assertEqual(cfg["allowed_kb_slugs"], [link.user.username])
            self.assertTrue(cfg["use_personal_memory"] and cfg["memory_external"])
            self.assertTrue(cfg["llm"]["wechat_chat"])
            self.assertNotIn("teams_chat", cfg["llm"])
            self.assertEqual((cfg["memory_input"], cfg["published_history"]), (question, []))
        await WeChatConnection.objects.filter(pk=self.first.pk).aupdate(last_seen=timezone.now())
        await self.ask("继续")
        self.assertEqual(answer.await_args.args[1]["published_history"], [("human", "订单状态"), ("ai", "答复")])
        self.assertIn("已清空", await self.ask("Hi EnGenie /new"))
        await self.ask("重新开始")
        self.assertEqual(answer.await_args.args[1]["published_history"], [])

    async def test_personal_inference_routes_are_scoped_to_one_turn(self):
        routes = []

        async def answer(thread, cfg):
            routes.append(personal_services.current("llm"))
            return "ok", []

        with patch("kb.personal_services.load_routes", side_effect=lambda uid: {"llm": uid}), \
                patch("kb.teams_chat._answer", side_effect=answer):
            self.assertEqual(await self.ask("first"), "ok")
            self.assertIsNone(personal_services.current("llm"))
            self.assertEqual(await self.ask("second", self.second), "ok")
        self.assertEqual(routes, [self.first.user_id, self.second.user_id])
        self.assertIsNone(personal_services.current("llm"))

    async def test_unlinked_or_changed_permissions_or_sources_discard_answer(self):
        async def unlink(*args):
            await WeChatConnection.objects.filter(pk=self.first.pk).adelete()
            return "not to be sent", []

        async def revoke(*args):
            await KnowledgeBase.objects.filter(slug="second").aupdate(created_by_id=self.first.user_id)
            return "not to be sent", []

        with patch("kb.teams_chat._answer", return_value=("private", [{"source": "missing.pdf"}])):
            self.assertIsNone(await self.ask("missing source"))
        with patch("kb.teams_chat._answer", side_effect=unlink):
            self.assertIsNone(await self.ask("unbind"))
        with patch("kb.teams_chat._answer", side_effect=revoke):
            self.assertIsNone(await self.ask("changed KB", self.second))
        self.assertFalse(self.chat.history)

    @override_settings(TEAMS_SHOW_SOURCES=False)
    async def test_agent_uses_wechat_text_mode_and_only_owners_catalog_and_memory(self):
        for link in (self.first, self.second):
            await sync_to_async(edit_entries)(link.user_id, "add", {
                "text": "项目代号 " + link.user.username + "-private", "kind": "knowledge"})
        fact = "周三在青栎厅交接。"
        model = ConversationModel(responses=[
            call("save_personal_memory", {"quote": fact, "kind": "knowledge"}, "teach"),
            AIMessage(content="已记住。")])
        with patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
                patch("kb.agent._get_llm", return_value=model), \
                patch("langchain.agents.create_agent", wraps=create_agent) as created:
            self.assertEqual(await self.ask("记住：" + fact), "已记住。")
        tools = {getattr(tool, "name", None) or tool.__name__ for tool in created.call_args.kwargs["tools"]}
        self.assertTrue({"kb_search", "tracker_lookup", "save_personal_memory"} <= tools)
        self.assertFalse({"propose_automation", "request_verified_export", "tracker_show_value", "write_analysis"} & tools)
        prompt = str([m.content for m in model.seen[0] if m.type == "system"])
        self.assertIn("当前在 微信 聊天里回答", prompt)
        self.assertIn("first-private", prompt)
        self.assertNotIn("second", prompt)
        self.assertNotIn("Teams 聊天", prompt)
        self.assertTrue(await PersonalMemoryEntry.objects.filter(user_id=self.first.user_id, text=fact).aexists())
        self.assertFalse(await PersonalMemoryEntry.objects.filter(user_id=self.second.user_id, text=fact).aexists())

    async def test_model_errors_are_redacted(self):
        with patch("kb.agent._build_agent", side_effect=ValueError("sensitive text")), \
                patch("kb.agent.traceback.print_exc") as printed:
            self.assertEqual(await self.ask("question"), teams_chat.RETRY)
        printed.assert_not_called()
        self.assertFalse(self.chat.history)
