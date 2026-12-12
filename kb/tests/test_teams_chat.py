"""Exercise routing, pairing, isolation and final answer publication without a tenant."""
import json
from copy import deepcopy
import os
from io import StringIO
from tempfile import NamedTemporaryFile
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

from asgiref.sync import sync_to_async
from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from accounts.models import TeamsChatLink
from accounts.teams_link import _generate, _scope
from kb import teams_chat as chat
from kb.memory_tools import make_memory_tools
from kb.models import KnowledgeBase, PersonalMemoryEntry as Entry
from kb.personal_memory import edit_entries
from kb.prompt_context import memory_context
from kb.tests.test_conversation_context import ConversationModel, call
from kb.tests.test_teams_socket import ACTIVITY, APP_ID, TENANT

SENDER = ACTIVITY["from"]["aadObjectId"]


def message(text="订单状态", *, group=False, sender=SENDER, cid="chat-id", mid=None):
    a = deepcopy(ACTIVITY)
    a["id"] = mid or str(uuid4())
    a["from"]["aadObjectId"] = sender
    a["conversation"]["id"] = cid
    a["conversation"]["isGroup"] = group
    if group:
        a["text"] = "<at>EnGenie</at> " + text
    else:
        a["conversation"]["conversationType"] = "personal"
        a["text"] = text
        a.pop("entities")
    return a


def owner_group(text, owner):
    """A group message from the owner channel's signed-in account itself, as kb/teams_owner.py hands it over."""
    a = message(text, group=True, sender=owner)
    channel = str(chat.teams_link.OWNER_CHANNEL)
    a["conversation"]["tenantId"] = a["channelData"]["tenant"]["id"] = channel
    a["recipient"]["id"] = owner
    a["entities"] = [{"type": "mention", "text": "<at>EnGenie</at>", "mentioned": {"id": owner, "name": "EnGenie"}}]
    return a


@override_settings(TEAMS_APP_ID=APP_ID, TEAMS_TENANT_ID=TENANT, TEAMS_GROUP_KBS=())
class TeamsChatTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("teams-sender")
        self.identity = TeamsChatLink.objects.create(
            tenant_id=TENANT, app_id=APP_ID, user=self.user, object_id=SENDER, linked_at=timezone.now())
        self.bot = chat.TeamsChat()
        answer = patch("kb.teams_chat._answer", new_callable=AsyncMock)
        self.reply = answer.start()
        self.addCleanup(answer.stop)
        self.reply.return_value = "答复", []

    def test_fail_closed_for_other_tenants_bots_events_channels_or_missing_identities(self):
        self.assertEqual(chat.question(ACTIVITY).text, "订单状态")
        self.assertEqual(chat.question(message("hi")).text, "hi")
        for path, value in (
                ("channelId", "webchat"), ("type", "messageUpdate"), ("type", "invoke"),
                ("conversation.conversationType", "channel"), ("conversation.conversationType", ""),
                ("conversation.isGroup", True), ("conversation.tenantId", str(uuid4())),
                ("channelData.tenant.id", str(uuid4())), ("from.aadObjectId", "missing"),
                ("recipient.id", "28:" + str(uuid4())), ("from.role", "bot"),
                ("channelData.team", {"id": "123"}), ("conversation.id", ""), ("id", None)):
            a = message()
            keys = path.split(".")
            (a if len(keys) == 1 else a[keys[0]] if len(keys) == 2 else a[keys[0]][keys[1]])[keys[-1]] = value
            with self.subTest(path=path):
                self.assertIsNone(chat.question(a))
        a = message()
        del a["conversation"]["tenantId"]
        self.assertIsNotNone(chat.question(a))
        del a["channelData"]
        self.assertIsNone(chat.question(a))

    async def test_only_real_group_mentions_and_never_unaddressed_chatter(self):
        for text in ("hi EnGenie", "@EnGenie 看订单", "<at>EnGenie</at>"):
            a = message(group=True)
            a.update(text=text, entities=[])
            self.assertIsNone(await self.bot(a))
        a = message(group=True)
        a["entities"][0]["mentioned"] = {"id": "someone-else"}
        self.assertIsNone(await self.bot(a))
        self.reply.assert_not_awaited()
        self.assertEqual(await self.bot(message("hi", group=True)), "答复")
        cfg = self.reply.call_args.args[1]
        self.assertEqual(cfg["question"], "hi")
        self.assertEqual(cfg["allowed_kb_slugs"], [])
        self.assertFalse(cfg["use_personal_memory"])

    def test_personal_memory_is_read_and_saved_only_where_the_asker_alone_reads_the_answer(self):
        private = chat._prepare(chat.question(message("记得什么")), None)[1]
        self.assertEqual((private["use_personal_memory"], private["memory_external"], private["memory_input"]),
                         (True, True, "记得什么"))
        self.assertEqual((private["llm"]["teams_memory"], private["user_id"]), ("private", self.user.pk))
        group = chat._prepare(chat.question(message("记得什么", group=True)), None)[1]
        self.assertEqual((group["use_personal_memory"], group["llm"]["teams_memory"]), (False, "others"))
        self.assertNotIn("memory_external", group)

    async def test_pair_in_private_only_and_never_send_codes_to_model(self):
        person = await get_user_model().objects.acreate(username="second-user")
        sender = str(uuid4())
        code = await sync_to_async(_generate)(person, _scope())
        self.assertEqual(await self.bot(message(sender=sender)), chat.LINK)
        self.assertIn("请勿", await self.bot(message("link " + code, group=True, sender=sender)))
        self.assertIn("已绑定", await self.bot(message("link " + code.lower(), sender=sender)))
        self.assertIn("无法绑定", await self.bot(message("link " + code, sender=sender)))
        self.assertEqual(await self.bot(message("link invalid", sender=sender)), chat.LINK)
        self.reply.assert_not_awaited()
        self.assertEqual(await self.bot(message(sender=sender)), "答复")
        self.assertEqual(self.reply.call_args.args[1]["user_id"], person.pk)
        self.assertNotIn(code, repr(self.bot.history))

    async def test_a_greeting_before_the_text_is_dropped_so_one_command_serves_both_channels(self):
        person = await get_user_model().objects.acreate(username="greeted")
        sender = str(uuid4())
        code = await sync_to_async(_generate)(person, _scope())
        self.assertEqual(chat.question(message("Hi EnGenie, 订单状态")).text, "订单状态")
        self.assertEqual(chat.question(message("hey engenie！")).text, "")
        self.assertEqual(await self.bot(message("Hey Engenie")), chat.HELP + "\n" + chat.LINK)
        for text in ("EnGenie 订单状态", "hi Engine 订单状态", "hidden Engenie 订单状态"):
            self.assertEqual(chat.question(message(text)).text, text)
        self.assertIn("已绑定", await self.bot(message("Hi EnGenie link " + code, sender=sender)))
        self.reply.assert_not_awaited()

    async def test_thread_per_person_per_conversation_and_audience_and_de_duplicate(self):
        person = await get_user_model().objects.acreate(username="other")
        other = str(uuid4())
        await TeamsChatLink.objects.acreate(tenant_id=TENANT, app_id=APP_ID,
                                            object_id=other, user=person, linked_at=timezone.now())
        a = message("private")
        await self.bot(a)
        personal_thread = self.reply.call_args.args[0]
        self.assertIsNone(await self.bot(a))
        self.reply.assert_awaited_once()
        await self.bot(message("group", group=True))
        self.assertNotEqual(personal_thread, self.reply.call_args.args[0])
        self.assertEqual(self.reply.call_args.args[1]["published_history"], [])
        for other_message in (message(group=True, sender=other), message(group=True, cid="different")):
            await self.bot(other_message)
            self.assertEqual(self.reply.call_args.args[1]["published_history"], [])
        await self.bot(message("继续", group=True))
        self.assertEqual(self.reply.call_args.args[1]["published_history"], [("human", "group"), ("ai", "答复")])
        await self.bot(message("继续"))
        self.assertEqual(self.reply.call_args.args[1]["published_history"], [("human", "private"), ("ai", "答复")])
        self.assertEqual(personal_thread, self.reply.call_args.args[0])
        await self.bot(message("/new"))
        await self.bot(message())
        self.assertEqual(self.reply.call_args.args[1]["published_history"], [])

    @override_settings(TEAMS_GROUP_KBS=("safe", "private", "department"))
    def test_catalog_and_actual_agent_tools_obey_the_group_allowlist(self):
        from kb.agent import _build_agent
        safe = KnowledgeBase.objects.create(slug="safe", name="Approved library", is_folder=True)
        KnowledgeBase.objects.create(slug="child", name="Child", parent=safe)
        KnowledgeBase.objects.create(slug="unapproved", name="Unapproved library")
        KnowledgeBase.objects.create(slug="private", name="Private library", visibility="individual", created_by=self.user)
        KnowledgeBase.objects.create(slug="department", name="Dept library", department="销售")
        _, cfg, _ = chat._prepare(chat.question(message(group=True)), None)
        self.assertEqual(cfg["allowed_kb_slugs"], ["child", "safe"])
        self.assertEqual(chat._prepare(chat.question(message()), None)[1]["allowed_kb_slugs"],
                         ["child", "private", "safe", "unapproved"])
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "teams", cfg["llm"], 5, None, relationship_user_id=self.user.pk, retrieval_state={},
                         allowed_kb_slugs=cfg["allowed_kb_slugs"], department=cfg["department"])
        prompt = create.call_args.kwargs["system_prompt"]
        self.assertIn("Approved library", prompt)
        for hidden in ("Private library", "Dept library", "Unapproved library", "write_analysis"):
            self.assertNotIn(hidden, prompt)
        tools = {fn.__name__: fn for fn in create.call_args.kwargs["tools"]}
        self.assertFalse(set(tools) & {"propose_automation", "check_analysis", "tracker_show_value", "request_verified_export"})
        for slug in ("unapproved", "private", "department"):
            self.assertIn("不存在", tools["kb_search"]("hi", kb_slug=slug))

    async def test_unlink_during_generation_and_mismatched_citations_block_publication(self):
        self.reply.return_value = "private answer", [{"kb_slug": "restricted", "source": "secret"}]
        self.assertEqual(await self.bot(message(group=True)), chat.CHANGED)
        async def unlink(*args):
            await self.identity.adelete()
            return "do not send", []
        self.reply.side_effect = unlink
        self.assertEqual(await self.bot(message()), chat.CHANGED)
        self.assertEqual(await self.bot(message()), chat.LINK)
        self.assertFalse(self.bot.history)

    async def test_permissions_changed_or_idle_history_is_dropped(self):
        kb = await KnowledgeBase.objects.acreate(slug="active", name="active")
        await self.bot(message("sensitive context"))
        await KnowledgeBase.objects.filter(pk=kb.pk).aupdate(department="Other")
        await self.bot(message("继续"))
        self.assertFalse(self.reply.call_args.args[1]["published_history"])
        with patch("kb.teams_chat.HISTORY_SECONDS", -1):
            await self.bot(message("继续"))
        self.assertFalse(self.reply.call_args.args[1]["published_history"])

    def test_oversized_sources_are_not_kept_as_unverifiable_history(self):
        self.bot._remember("t", "stamp", [("q", "reply", [])])
        self.assertIn("t", self.bot.history)
        self.bot._remember("t", "stamp", [("q", "reply", []),
                                            ("q2", "result", [{"source": "X" * chat.MAX_HISTORY_BYTES}])])
        self.assertNotIn("t", self.bot.history)

    async def test_system_errors_never_return_exception_or_partial_text(self):
        self.reply.side_effect = RuntimeError("SECRET")
        with self.assertLogs("kb.teams_chat", "WARNING") as log:
            self.assertEqual(await self.bot(message()), chat.RETRY)
        self.assertNotIn("SECRET", str(log.output))
        self.assertFalse(self.bot.history)


@override_settings(TEAMS_APP_ID=APP_ID, TEAMS_TENANT_ID=TENANT, TEAMS_GROUP_KBS=())
class ChatExecutionTests(TransactionTestCase):
    async def test_private_search_followup_and_group_use_real_agent_with_distinct_inputs(self):
        from langchain_core.messages import AIMessage
        from kb.models import Document
        from kb.tests.test_conversation_context import ConversationModel, call

        user = await get_user_model().objects.acreate(username="teams-agent")
        await TeamsChatLink.objects.acreate(tenant_id=TENANT, app_id=APP_ID, user=user,
                                            object_id=SENDER, linked_at=timezone.now())
        kb = await KnowledgeBase.objects.acreate(name="Private manual", slug="private-manual",
                                                  visibility="individual", created_by=user)
        doc = await Document.objects.acreate(kb=kb, original_name="guide.pdf", status="completed",
                                             md_content="bearing manual")
        rows = [{"doc_id": str(doc.pk), "source": doc.original_name, "kb_slug": kb.slug,
                 "chunk_id": "bearing-1", "text": "Check every three days.", "section": "Maintenance"}]
        model = ConversationModel(responses=[
            call("kb_search", {"query": "bearing interval", "kb_slug": kb.slug}, "search-1"),
            call("kb_read_chunks", {"candidate_ids": ["C1"]}, "read-1"),
            call("kb_select_evidence", {"candidate_ids": ["C1"]}, "select-1"),
            AIMessage(content="Every three days [1]."),
            AIMessage(content="Yes, every three days."),
            AIMessage(content="Hello group."),
        ])
        bot = chat.TeamsChat()
        with patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
             patch("kb.agent._get_llm", return_value=model), patch("kb.retriever.search", return_value=rows), \
             patch("kb.provenance.annotate_results"), patch("kb.keyword_index.get_chunks", return_value=rows):
            answer = await bot(message("Bearing interval?"))
            self.assertIn("Every three days", answer)
            self.assertIn("guide.pdf", answer)
            self.assertIn("Yes", await bot(message("Really?")))
            self.assertIn("Every three days", str(model.seen[-1]))
            self.assertEqual(await bot(message("Hello", group=True)), "Hello group.")
            for forbidden in ("Every three days", "guide.pdf", "private-manual", "Bearing interval?"):
                self.assertNotIn(forbidden, str(model.seen[-1]))


class AgentBridgeTests(TestCase):
    async def test_agent_does_not_print_model_errors_containing_prompts(self):
        from kb.agent import run_agent_stream
        cfg = {"llm": {"teams_chat": True}, "top_k": 5}
        with patch("kb.agent._build_agent", side_effect=ValueError("secret input")), \
             patch("kb.agent.traceback.print_exc") as printed:
            events = [event async for event in run_agent_stream("hello", "teams-test", "", cfg)]
        printed.assert_not_called()
        self.assertEqual(events[-1][0], "error")
        self.assertNotIn("secret input", repr(events))

    async def test_only_final_text_and_numbered_sources_no_thoughts_or_tool_events(self):
        async def stream(*args):
            yield "reasoning", {"text": "private"}
            yield "tool_end", {"text": "tool output"}
            yield "token", {"text": "Hello"}
            yield "citations", {"replace": True, "citations": [
                {"doc_id": "1", "source": "guide.pdf", "citation_number": 1}]}
            yield "token", {"text": " [1]"}
        cfg = {"question": "question", "llm": {}}
        with patch("kb.agent.run_agent_stream", stream):
            reply, _ = await chat._answer("abc", cfg)
            self.assertEqual(reply, "Hello [1]\n\n[1] guide.pdf")
            cfg["llm"]["qa_enhance"] = True
            self.assertIsNone(await chat._answer("abc", cfg))
        for kind in ("verify", "error"):
            async def fail(*args):
                yield "token", {"text": "unverified"}
                yield kind, {"ok": False, "message": "private"}
            with patch("kb.agent.run_agent_stream", fail):
                self.assertIsNone(await chat._answer("abc", {"question": "hi", "llm": {}}))

    @override_settings(TEAMS_SHOW_SOURCES=False)
    async def test_an_answer_shown_without_sources_carries_no_marker_and_no_list(self):
        async def stream(*args):
            yield "token", {"text": "Hello [1] and [2][3], see [4, 5] and [6-7]."}
            yield "citations", {"replace": True, "citations": [
                {"doc_id": "1", "source": "guide.pdf", "citation_number": 1}]}
        with patch("kb.agent.run_agent_stream", stream):
            reply, citations = await chat._answer("abc", {"question": "question", "llm": {"teams_chat": True}})
        self.assertEqual(reply, "Hello and, see and.")
        self.assertEqual(len(citations), 1)   # still handed back: publishing keeps checking them

    def test_the_teams_prompt_is_brief_only_where_that_costs_no_evidence(self):
        from kb.prompt_context import chat_instructions
        teams = chat_instructions(text_only=True)
        for asked in ("不写开场白", "先检索并读到原文再写", "查不到就明确说查不到", "不把多个条目合并成一个大概",
                      "依据编号"):
            self.assertIn(asked, teams)
        # Leading with a conclusion in few words made a small model sketch a wrong answer from one search hit.
        for not_asked in ("先给结论", "不超过 200 字", "再问一句是否要展开", "不写依据编号"):
            self.assertNotIn(not_asked, teams)
        web = chat_instructions()
        self.assertNotIn("Teams 聊天", web)
        self.assertIn("精确单值用卡片", web)                 # the web chat keeps its cards and its full answers

    @override_settings(TEAMS_SHOW_SOURCES=False)
    def test_a_chat_that_shows_no_sources_still_makes_the_model_tie_each_claim_to_one(self):
        from kb.agent import _build_agent
        user = get_user_model().objects.create_user("wired")
        with patch("langchain.agents.create_agent") as create, patch("kb.agent._get_llm"):
            _build_agent("", "teams", {"teams_chat": True}, 5, None,
                         relationship_user_id=user.pk, retrieval_state={}, allowed_kb_slugs=[], department=[])
        prompt = create.call_args.kwargs["system_prompt"]
        self.assertIn("先检索并读到原文再写", prompt)
        self.assertIn("直接写出数值、单位和依据编号", prompt)
        guide = next(m for m in create.call_args.kwargs["middleware"] if type(m).__name__ == "CitationGuide")
        request = ModelRequest(model=None, messages=[HumanMessage(content="gcode 各个 item 的要求")], tools=[],
                               system_message=SystemMessage(content="Base rules"))
        prepared = guide.prepare(request).system_message.content
        self.assertTrue(prepared.startswith("Base rules"))
        self.assertIn("No numbered source is available yet", prepared)   # as on the web: nothing is read yet

    @override_settings(TEAMS_TENANT_ID=TENANT, TEAMS_APP_ID=APP_ID)
    def test_command_passes_credentials_only_to_socket(self):
        out = StringIO()
        with patch.dict(os.environ, {"FOS_TEAMS_CLIENT_SECRET": "", "FOS_TEAMS_CLIENT_SECRET_FILE": ""}):
            with self.assertRaises(CommandError):
                call_command("run_teams_bot", stdout=out)
        with patch.dict(os.environ, {"FOS_TEAMS_CLIENT_SECRET": "sample-secret"}), patch(
                "kb.management.commands.run_teams_bot.serve", new_callable=AsyncMock) as serve:
            call_command("run_teams_bot", stdout=out)
            self.assertEqual(serve.call_args.kwargs["tenant_id"], TENANT)
            self.assertIsInstance(serve.call_args.kwargs["handler"], chat.TeamsChat)
            self.assertNotIn("sample-secret", out.getvalue())
        with NamedTemporaryFile() as f:
            f.write(b"file-key\n")
            f.flush()
            with patch.dict(os.environ, {"FOS_TEAMS_CLIENT_SECRET": "", "FOS_TEAMS_CLIENT_SECRET_FILE": f.name}), patch(
                    "kb.management.commands.run_teams_bot.serve", new_callable=AsyncMock) as serve:
                call_command("run_teams_bot", stdout=out)
                self.assertEqual(serve.call_args.kwargs["client_secret"], "file-key")
                self.assertNotIn("file-key", out.getvalue())


class TeamsMemoryToolsTests(TestCase):
    """Memory of a channel that keeps no copy of its messages: the turn is the text the channel verified."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("teams-asker")

    def tools(self, text):
        return make_memory_tools(self.user.pk, None, None, text, [], external=True)

    def test_a_turn_that_is_not_stored_can_teach_and_look_up_memory(self):
        reader, writer = self.tools("请记住：交接在青栎厅。")
        result = json.loads(writer.invoke({"quote": "交接在青栎厅。", "kind": "knowledge"}))
        self.assertTrue(result["saved"], result)
        saved = Entry.objects.get(user=self.user)
        self.assertEqual((saved.text, saved.source_message), ("交接在青栎厅。", None))   # nothing stored to point at
        self.assertEqual(json.loads(reader.invoke({"list_all": True}))["memories"][0]["text"], "交接在青栎厅。")

    def test_nothing_is_saved_that_the_sender_did_not_write_or_did_not_want_kept(self):
        for text, asked in (("今天下雨。", {"quote": "交接在青栎厅。", "kind": "knowledge"}),
                            ("不要记住这句话：交接在青栎厅。", {"quote": "交接在青栎厅。", "kind": "knowledge"})):
            result = json.loads(self.tools(text)[1].invoke(asked))
            self.assertFalse(result["saved"], result)
        self.assertFalse(Entry.objects.exists())

    def test_a_chat_with_others_is_given_answer_preferences_and_no_knowledge(self):
        edit_entries(self.user.pk, "add", {"text": "回答只给要点。", "kind": "preference"})
        edit_entries(self.user.pk, "add", {"text": "备用钥匙由夜班保管。", "kind": "knowledge"})
        both = [note["text"] for note in memory_context(self.user.pk, "交接")[0]]
        self.assertEqual(sorted(both), sorted(["回答只给要点。", "备用钥匙由夜班保管。"]))
        self.assertEqual([note["text"] for note in memory_context(self.user.pk, "交接", preferences_only=True)[0]],
                         ["回答只给要点。"])

    def test_what_other_people_can_read_saves_without_looking_up_the_rest_of_the_memory(self):
        edit_entries(self.user.pk, "add", {"text": "备用钥匙由夜班保管。", "kind": "knowledge"})
        _, writer = make_memory_tools(self.user.pk, None, None, "请记住：交接在青栎厅。", [], external=True,
                                      others_can_read=True)
        for _ in range(2):
            result = json.loads(writer.invoke({"statement": "交接在青栎厅。", "kind": "knowledge"}))
            self.assertTrue(result["saved"], result)              # no review round: nothing else is shown to compare
            self.assertEqual(result["text"], "交接在青栎厅。")
            self.assertNotIn("备用钥匙", json.dumps(result, ensure_ascii=False))
        self.assertEqual(Entry.objects.filter(user=self.user).count(), 2)   # the same words are kept once


@override_settings(TEAMS_APP_ID=APP_ID, TEAMS_TENANT_ID=TENANT, TEAMS_GROUP_KBS=())
class TeamsMemoryExecutionTests(TransactionTestCase):
    """The real agent wiring, with a stand-in model: one private turn saves, one group turn only follows preferences."""

    async def test_a_private_chat_saves_what_the_asker_teaches_and_a_group_only_follows_preferences(self):
        user = await get_user_model().objects.acreate(username="teams-memory")
        await TeamsChatLink.objects.acreate(tenant_id=TENANT, app_id=APP_ID, object_id=SENDER, user=user,
                                            linked_at=timezone.now())
        await sync_to_async(edit_entries)(user.pk, "add", {"text": "回答只给要点。", "kind": "preference"})
        await sync_to_async(edit_entries)(user.pk, "add", {"text": "备用钥匙由夜班保管。", "kind": "knowledge"})
        fact = "交接在青栎厅。"
        question = fact + "帮我写一句提醒。"
        model = ConversationModel(responses=[
            call("save_personal_memory", {"quote": fact, "kind": "knowledge"}, "teach"),
            AIMessage(content="周三到青栎厅交接。"), AIMessage(content="好的。")])
        bot = chat.TeamsChat()
        with patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
                patch("kb.agent._get_llm", return_value=model), \
                patch("kb.teams_chat.teams_link.owner_user", return_value=user):   # the asker is that account
            self.assertEqual(await bot(message(question)), "周三到青栎厅交接。")
            saved = await Entry.objects.aget(user=user, text=fact)
            self.assertIsNone(saved.source_message)
            self.assertEqual(await bot(message(question, group=True)), "好的。")
        private = str([m.content for m in model.seen[0] if m.type == "system"])
        group = str([m.content for m in model.seen[-1] if m.type == "system"])
        self.assertIn("备用钥匙由夜班保管", private)            # alone with the asker: the whole memory
        self.assertNotIn("这里不能保存个人记忆", private)
        self.assertNotIn("回答只给要点", group)                   # a bot-channel group brings in nothing personal,
        self.assertNotIn("备用钥匙由夜班保管", group)             # not even the asker's way of answering
        self.assertIn("这里不能保存个人记忆", group)
        self.assertEqual(await Entry.objects.filter(user=user).acount(), 3)   # the group turn saved nothing

    async def test_the_account_itself_teaches_in_its_own_group_and_reads_nothing_back_there(self):
        user = await get_user_model().objects.acreate(username="teams-host")
        owner = str(uuid4())
        await TeamsChatLink.objects.acreate(tenant_id=chat.teams_link.OWNER_CHANNEL, app_id=owner, object_id=owner,
                                            user=user, linked_at=timezone.now())
        await sync_to_async(edit_entries)(user.pk, "add", {"text": "回答只给要点。", "kind": "preference"})
        await sync_to_async(edit_entries)(user.pk, "add", {"text": "备用钥匙由夜班保管。", "kind": "knowledge"})
        model = ConversationModel(responses=[
            call("save_personal_memory", {"statement": "交接在青栎厅。", "kind": "knowledge"}, "teach"),
            AIMessage(content="记住了。")])
        bot = chat.TeamsChat()
        with patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": False}), \
                patch("kb.agent._get_llm", return_value=model), \
                patch("kb.teams_chat.teams_link.owner_scope",
                      return_value={"tenant_id": chat.teams_link.OWNER_CHANNEL, "app_id": UUID(owner)}), \
                patch("langchain.agents.create_agent", wraps=create_agent) as created:
            activity = owner_group("记住：交接在青栎厅。", owner)
            self.assertEqual(await bot(activity, bot=(chat.teams_link.OWNER_CHANNEL, owner)), "记住了。")
        names = [getattr(tool, "name", None) or tool.__name__ for tool in created.call_args.kwargs["tools"]]
        self.assertIn("save_personal_memory", names)
        self.assertNotIn("search_personal_memory", names)      # what it would find could reach a reply others read
        saved = await Entry.objects.aget(user=user, text="交接在青栎厅。")
        self.assertIsNone(saved.source_message)
        prompt = str([m.content for m in model.seen[0] if m.type == "system"])
        self.assertIn("它让记住的内容存进它自己的记忆", prompt)
        self.assertIn("回答只给要点", prompt)                    # how to answer, as always where others read along
        self.assertNotIn("备用钥匙由夜班保管", prompt)
