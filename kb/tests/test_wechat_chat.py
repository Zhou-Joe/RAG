"""Exercise iLink chat isolation without contacting WeChat or a model service."""
import asyncio
import json
import sys
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from langchain.agents import create_agent
from langchain_core.messages import AIMessage

from accounts.models import WeChatConnection
from kb import personal_services, teams_chat
from kb.models import Document, KnowledgeBase, PersonalMemoryEntry, SharePointFile, SharePointSource, SiteConfig
from kb.personal_memory import edit_entries
from kb.search_coverage import report_limit
from kb.tests.test_conversation_context import ConversationModel, call
from kb.wechat_chat import HELP, ReceiverChat, WeChatChat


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

    async def test_receiver_survives_child_failure_and_keeps_only_published_history(self):
        self.chat = ReceiverChat()
        failed = Mock(returncode=1, communicate=AsyncMock(return_value=(b"", None)))
        ok = Mock(returncode=0, communicate=AsyncMock(return_value=(b'["ok", []]', None)))
        with patch("kb.teams_chat.llm_settings", return_value={"api_key": "private-key"}), \
                patch("kb.wechat_answer.asyncio.create_subprocess_exec", side_effect=[failed, ok, ok]) as spawn:
            self.assertEqual(await self.ask("first"), teams_chat.RETRY)
            self.assertEqual(await self.ask("/help"), HELP)
            self.assertFalse(self.chat.history)
            self.assertEqual(await self.ask("second question"), "ok")
            self.assertEqual(await self.ask("follow up"), "ok")
        self.assertEqual(spawn.await_count, 3)
        self.assertNotIn("second question", str(spawn.await_args_list))
        request = ok.communicate.await_args.args[0]
        self.assertNotIn(b"private-key", request)
        self.assertNotIn(self.first.peer_id.encode(), request)
        thread, payload = json.loads(request)
        self.assertTrue(thread.startswith("wechat-"))
        self.assertEqual(payload["allowed_kb_slugs"], ["first"])
        self.assertEqual(payload["published_history"], [["human", "second question"], ["ai", "ok"]])

    async def test_cancelled_receiver_stops_and_reaps_the_answer_worker(self):
        self.chat = ReceiverChat()
        started = asyncio.Event()

        async def wait_for_exit(data=None):
            if data is not None:
                started.set()
                await asyncio.Event().wait()
            return b"", None

        child = Mock(returncode=None, communicate=AsyncMock(side_effect=wait_for_exit))
        with patch("kb.wechat_answer.asyncio.create_subprocess_exec", return_value=child):
            task = asyncio.create_task(self.ask("stop this turn"))
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        child.kill.assert_called_once_with()
        self.assertEqual(child.communicate.await_count, 2)
        self.assertFalse(self.chat.history)

    async def test_deadline_reaps_a_stalled_subprocess_and_receiver_remains_available(self):
        self.chat = ReceiverChat()
        launch, timeout = asyncio.create_subprocess_exec, asyncio.timeout
        children = []

        async def stall(*args, **kwargs):
            child = await launch(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
            children.append(child)
            return child

        with patch("kb.wechat_answer.asyncio.create_subprocess_exec", side_effect=stall), \
                patch("kb.wechat_answer.asyncio.timeout", side_effect=lambda _: timeout(0.1)):
            self.assertEqual(await self.ask("stalled"), teams_chat.RETRY)
        self.assertIsNotNone(children[0].returncode)
        self.assertEqual(await self.ask("/help"), HELP)
        self.assertFalse(self.chat.history)

    async def test_incomplete_semantic_search_suppresses_a_confident_negative(self):
        await Document.objects.acreate(kb=await KnowledgeBase.objects.aget(slug="first"),
                                       original_name="notes.txt", status="completed")
        model = ConversationModel(responses=[
            call("kb_search", {"query": "check", "kb_slug": "first"}, "search"),
            AIMessage(content="没有匹配的记录。")])
        with patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
                patch("kb.agent._get_llm", return_value=model), \
                patch("kb.retriever.get_kb_vectorstore", side_effect=OSError("unavailable")), \
                patch("kb.keyword_index.search", return_value=[]), patch("kb.retriever._merge_graph"):
            answer = await self.ask("有没有匹配记录？")
        self.assertIn("1 个知识库的语义检索未完成", answer)
        self.assertNotIn("没有匹配", answer)
        _, _, turns = next(iter(self.chat.history.values()))
        self.assertEqual(turns, [("有没有匹配记录？", answer, [])])

    async def test_candidate_limit_is_visible_only_on_the_affected_turn(self):
        async def limited(*args):
            await asyncio.to_thread(report_limit, "原文阅读")
            return "已核实的结果", []

        with patch("kb.teams_chat._answer", side_effect=limited):
            reply = await self.ask("查询")
        self.assertIn("可能有遗漏", reply)
        self.assertIn("原文阅读", reply)
        self.assertIn("已核实的结果", reply)
        with patch("kb.teams_chat._answer", return_value=("ok", [])):
            self.assertEqual(await self.ask("继续"), "ok")

    async def test_mailbox_growth_preserves_followups_but_lost_sources_still_reset_history(self):
        box = await KnowledgeBase.objects.acreate(
            slug="inbox", name="inbox", is_folder=True, visibility="individual", created_by_id=self.first.user_id)
        await SharePointSource.objects.acreate(kb=box, provider="outlook")
        added = await KnowledgeBase.objects.acreate(parent=box, slug="first-email", name="first-email")
        with patch("kb.teams_chat._answer", return_value=("两封", [])) as answer:
            await self.ask("今天几封邮件？")
            await KnowledgeBase.objects.acreate(parent=box, slug="new-email", name="new-email")
            await self.ask("第一封呢？")
            cfg = answer.await_args.args[1]
            self.assertIn("new-email", cfg["allowed_kb_slugs"])
            self.assertEqual(cfg["published_history"], [("human", "今天几封邮件？"), ("ai", "两封")])
            await added.adelete()
            await self.ask("再看看")
            self.assertEqual(answer.await_args.args[1]["published_history"], [])

    async def test_new_mail_during_generation_keeps_answer_but_does_not_widen_that_turn(self):
        box = await KnowledgeBase.objects.acreate(slug="inbox", name="inbox", is_folder=True)
        await SharePointSource.objects.acreate(kb=box, provider="outlook")

        async def sync_during_answer(thread, cfg):
            await KnowledgeBase.objects.acreate(parent=box, slug="arriving", name="arriving")
            self.assertNotIn("arriving", cfg["allowed_kb_slugs"])
            return "before sync", []

        with patch("kb.teams_chat._answer", side_effect=sync_during_answer):
            self.assertEqual(await self.ask("what arrived?"), "before sync")

    async def test_outlook_day_uses_local_receipt_time_and_retains_only_validated_replies(self):
        box = await KnowledgeBase.objects.acreate(
            slug="inbox", name="inbox", is_folder=True, visibility="individual", created_by_id=self.first.user_id)
        source = await SharePointSource.objects.acreate(kb=box, provider="outlook")
        chunks = {}
        for i, stamp in enumerate(("2026-12-13T15:59:59", "2026-12-13T16:00:00",
                                   "2026-12-14T15:59:59", "2026-12-14T16:00:00")):
            slug = f"msg-{i}"
            child = await KnowledgeBase.objects.acreate(parent=box, slug=slug, name=slug)
            body = f"# Mail {i}\n\n**Date:** {stamp}+00:00\n\n今天的邮件"
            doc = await Document.objects.acreate(kb=child, original_name=stamp[:10] + " mail.txt",
                file_type="txt", status="completed", md_content=body, chunk_count=2)
            await SharePointFile.objects.acreate(source=source, current=doc, remote_id=slug)
            chunks[slug] = [{"text": body, "chunk_id": slug}, {"text": "quoted mail", "chunk_id": slug+"x"}]
        model = ConversationModel(responses=[
            call("outlook_day", {"kb_slug": "inbox", "received_on": "2026-12-14"}, "by-day"),
            call("kb_read_chunks", {"candidate_ids": ["C1", "C2"]}, "read"),
            call("kb_select_evidence", {"candidate_ids": ["C1", "C2"]}, "select"),
            AIMessage(content="两封 [1][2]")])
        with timezone.override("Asia/Shanghai"), patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
                patch("kb.agent._get_llm", return_value=model), \
                patch("kb.outlook_search.get_chunks", side_effect=lambda slug, _, *, document_id: chunks[slug]) as fetched, \
                patch("kb.keyword_index.get_chunks", side_effect=lambda slug, _, *, document_id: chunks[slug]), \
                patch("kb.retriever.search_folder") as broad:
            reply = await self.ask("今天有什么邮件？")
            self.assertIn("两封", reply)
            self.assertNotIn("上限", reply)
            self.assertEqual([c.args[0] for c in fetched.call_args_list], ["msg-2", "msg-1"])
            broad.assert_not_called()
            await Document.objects.filter(kb__slug="msg-1").aupdate(md_content="changed")
            with patch("kb.teams_chat._answer", return_value=("ok", [])) as followup:
                await self.ask("第二封呢？")
                self.assertFalse(followup.await_args.args[1]["published_history"])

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
