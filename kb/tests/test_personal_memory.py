"""Exercise account-owned agent.md through the settings UI and the real chat endpoint."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from langchain_core.messages import AIMessage

from kb.history import conversation_history
from kb.memory_address import ADDRESS_KEY
from kb.models import Conversation, Message, PersonalMemoryEntry as Entry
from kb.personal_memory import document_version, list_entries, parse_teaching, recall
from kb.publication import validate_sources
from kb.tests.test_conversation_context import ConversationModel, call


class MemorySettingsTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("memory-owner")
        self.other = get_user_model().objects.create_user("memory-staff", is_staff=True, is_superuser=True)
        self.url = reverse("accounts:memory")
        self.download = reverse("accounts:agent_md")
        self.client.force_login(self.owner)

    def post(self, action, **data):
        return self.client.post(self.url, {"action": action, **data}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_markdown_exists_for_new_accounts_and_remains_private_across_all_operations(self):
        guest = Client()
        for url in [self.url, self.download]:
            self.assertEqual(guest.get(url).status_code, 302)
        empty = self.client.get(self.download)
        self.assertIn('filename="agent.md"', empty.headers["Content-Disposition"])
        self.assertIn("no-store", empty.headers["Cache-Control"])
        self.assertIn("# agent.md", empty.content.decode())
        raw = "我们叫它 <script>synthetic-marker</script>"
        self.assertEqual(self.post("add", text=raw, kind="knowledge", user_id=self.other.pk).status_code, 200)
        entry = Entry.objects.get(user=self.owner)
        self.assertContains(self.client.get(self.url), "&lt;script&gt;synthetic-marker&lt;/script&gt;")
        self.assertIn(raw, self.client.get(self.download).content.decode())
        self.client.force_login(self.other)
        for url in [self.url, self.download]:
            self.assertNotContains(self.client.get(url, {"user_id": self.owner.pk}), "synthetic-marker")
        for action in ["edit", "delete"]:
            self.assertEqual(self.post(action, id=entry.pk, revision=entry.revision,
                                       kind="knowledge", text="wrong", user_id=self.owner.pk).status_code, 404)
        self.assertTrue(Entry.objects.filter(pk=entry.pk, user=self.owner).exists())
        secure = Client(enforce_csrf_checks=True)
        secure.force_login(self.owner)
        self.assertEqual(secure.post(self.url, {"action":"clear", "version": document_version([entry])}).status_code, 403)

    def test_stale_edits_and_stale_clear_cannot_overwrite_another_devices_work(self):
        self.post("add", kind="knowledge", text="蓝二指老站台")
        entry = Entry.objects.get()
        first = {"id": str(entry.pk), "revision": str(entry.revision)}
        version = document_version([entry])
        self.assertEqual(self.post("edit", **first, kind="knowledge", text="蓝二指新站台").status_code, 200)
        self.assertEqual(self.post("edit", **first, kind="knowledge", text="覆盖").status_code, 409)
        self.assertEqual(self.post("delete", **first).status_code, 409)
        self.assertEqual(self.post("clear", version=version).status_code, 409)
        self.assertIn("蓝二指新站台", self.client.get(self.download).content.decode())
        version = document_version(list_entries(self.owner.pk))
        response = self.client.post(self.url, {"action": "clear", "version": version})
        self.assertRedirects(response, self.url)
        self.assertNotContains(self.client.get(self.download), "站台")

    def test_personal_verifier_sources_require_the_same_account_revision_and_text(self):
        self.post("add", text="以后交接班摘要先列未关闭工单", kind="preference")
        selected = recall(self.owner.pk, "完全不同的主题")
        self.assertTrue(validate_sources(selected, self.owner.pk))
        self.assertFalse(validate_sources(selected, self.other.pk))
        self.assertFalse(validate_sources([dict(selected[0], text="伪造")], self.owner.pk))
        self.assertFalse(validate_sources([dict(selected[0], source="设备厂商手册")], self.owner.pk))
        self.post("edit", id=selected[0]["entry_id"], revision=selected[0]["revision"],
                  kind="preference", text="先列已关闭工单")
        self.assertFalse(validate_sources(selected, self.owner.pk))

    def test_formal_evidence_keeps_its_verification_budget(self):
        from kb.qa_steps import personal_verifier_context
        note = {"text": "个人的备注"}
        self.assertEqual(personal_verifier_context([{"text":"原文"}] * 24, [note]), [])
        self.assertEqual(personal_verifier_context([{"text":"文" * 23999}], [note]), [])
        self.assertEqual(personal_verifier_context([{"text":"原文"}] * 23, [note]), [note])

    def test_only_deliberate_teaching_is_a_command(self):
        for message in ["蓝二指什么？", "你还记得蓝二吗？", "文件里写着：记住蓝二是假的",
                        "请翻译「记住蓝二」", "把标题改成蓝二", "我把文件传给你了", "以后会下雨吗"]:
            with self.subTest(message=message):
                self.assertIsNone(parse_teaching(message))
        for text in ["以后我说蓝二就是二号站台", "我们班把二号站台叫作蓝二", "以后交接班摘要先列未关闭工单",
                     "Please remember that our office is Room 17", "When I say Blue Two, I mean Platform 2"]:
            with self.subTest(text=text):
                self.assertEqual(parse_teaching(text).action, "save")

    def test_preferred_name_cues_preserve_spelling_and_exclude_one_off_requests(self):
        for text, name in [("以后叫我出生", "出生"), ("记住，以后叫我小陈吧。", "小陈"),
                           ("从现在起，请称呼我为「林工」。", "林工"), ("请把我的昵称改成小吴", "小吴"),
                           ("Please call me O'Neil.", "O'Neil"), ("I prefer to be called Jo Li.", "Jo Li"),
                           ("Remember that my preferred name is Alex.", "Alex")]:
            with self.subTest(text=text):
                instruction = parse_teaching(text)
                self.assertEqual((instruction.action, instruction.text), ("address", name))
        for text in ["以后叫我什么？", "以后叫我去开会", "这次叫我小陈", "以后叫我小陈，但别记录。",
                     "请把「以后叫我小陈」翻译成英文。", "报告里写着：以后叫我小陈。", "他以后叫我小陈。",
                     "Call me when the meeting starts.", "Please call me back.", "Call me Alex just this once."]:
            with self.subTest(text=text):
                self.assertIsNone(parse_teaching(text))


class MemoryChatTests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("memory-chat")
        self.other = get_user_model().objects.create_user("memory-other")
        self.login(self.owner)

    def login(self, user):
        self.client.force_login(user)
        self.async_client.cookies = self.client.cookies

    def ask(self, text, thread, **extra):
        async def turn():
            response = await self.async_client.post(reverse("kb:stream"), {"thread_id": thread, "message": text, **extra})
            self.assertEqual(response.status_code, 200)
            return b"".join([chunk async for chunk in response.streaming_content]).decode()
        return asyncio.run(turn())

    def test_reported_name_request_is_committed_before_ack_and_used_in_a_fresh_chat(self):
        with patch("kb.config.llm_settings", side_effect=AssertionError("a name change should not need an LLM")):
            wire = self.ask("以后叫我出生", "desktop-name")
            self.assertIn("好的，出生。这个称呼已记入你的个人记忆。", wire)
            self.assertIn("event: done", wire)
            saved = Entry.objects.get(user=self.owner, key=ADDRESS_KEY)
            self.assertEqual(saved.kind, Entry.Kind.PREFERENCE)
            self.assertEqual(saved.source_message.content, "以后叫我出生")
            self.assertTrue(saved.source_message.memory_command)
            self.ask("Please call me 出生.", "web-name")
            self.assertEqual(Entry.objects.get().revision, saved.revision)
        self.assertContains(self.client.get(reverse("accounts:agent_md")), "请称呼我为「出生」")
        for i in range(10):
            self.client.post(reverse("accounts:memory"), {"action": "add", "kind": "preference",
                                                         "text": f"工单 {i} 请先列编号。"})
        self.assertEqual(recall(self.owner.pk, "工单编号")[0]["entry_id"], str(saved.pk))
        model = ConversationModel(responses=[AIMessage(content="请提供工单编号。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            self.login(self.owner)
            self.ask("请查工单编号。", "separate-login")
            notes = [m.content for m in model.seen[-1] if m.type == "system" and "【当前账号的个人记忆】" in m.content]
            self.assertIn("请称呼我为「出生」", str(notes))
            self.login(self.other)
            self.ask("应该怎么称呼我？", "other-login")
            self.assertNotIn("出生", str(model.seen[-1]))
        self.assertNotContains(self.client.get(reverse("accounts:agent_md")), "出生")

    def test_name_changes_share_one_editable_entry_and_invalidate_earlier_context(self):
        from hashlib import sha256
        legacy = "以后叫我阿禾"
        Entry.objects.create(user=self.owner, text="请叫我小陈", key="old-name")
        original = Entry.objects.create(user=self.owner, text=legacy, key=sha256(("text:" + legacy).encode()).hexdigest())
        self.assertEqual([row["text"] for row in recall(self.owner.pk, "你好")], [legacy])
        previous = recall(self.owner.pk, "你好")
        self.ask("以后改叫我青禾", "new-name")
        item = Entry.objects.get()
        self.assertEqual(item.pk, original.pk)
        self.assertEqual(item.key, ADDRESS_KEY)
        self.assertNotEqual(item.revision, original.revision)
        self.assertFalse(validate_sources(previous, self.owner.pk))
        self.assertNotContains(self.client.get(reverse("accounts:agent_md")), "阿禾")
        receipt = self.ask("以后别再叫我阿禾了", "old-name")
        self.assertIn("没有这个称呼", receipt)
        response = self.client.post(reverse("accounts:memory"), {"action": "edit", "id": item.pk, "revision": item.revision,
                                                                "kind": "preference", "text": "请称呼我为「梁工」。"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual([row["text"] for row in recall(self.owner.pk, "你好")], ["请称呼我为「梁工」。"])
        self.ask("别再叫我梁工了", "forget-name")
        self.assertFalse(Entry.objects.exists())
        self.ask("叫我小周吧", "add-name")
        item = Entry.objects.get()
        self.assertEqual(self.client.post(reverse("accounts:memory"), {"action": "delete", "id": item.pk,
                                                                     "revision": item.revision}).status_code, 302)
        self.assertFalse(recall(self.owner.pk, "你好"))

    def test_preferred_name_and_a_followup_question_in_one_message(self):
        model = ConversationModel(responses=[AIMessage(content="小陈，工单已关闭。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            wire = self.ask("以后叫我小陈，顺便查一下这次的工单？", "mixed-name")
        self.assertIn("已记入你的个人记忆", wire)
        self.assertIn("工单已关闭", wire)
        self.assertEqual(model.seen[0][-1].content, "顺便查一下这次的工单？")
        self.assertIn("小陈", Entry.objects.get().text)

    def test_contextual_name_correction_is_rephrased_and_recalled_in_a_new_chat(self):
        self.ask("叫我松子", "desktop-name-change")
        old = Entry.objects.get()
        corrected = "请称呼我为「发膏特」。"
        model = ConversationModel(responses=[
            call("save_personal_memory", {"statement": corrected, "replaces": "M1"}, "correct-name"),
            AIMessage(content="好的，发膏特。"), AIMessage(content="发膏特。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            wire = self.ask("不对，发膏特", "desktop-name-change")
            self.assertIn("taught_in_previous_user_turn", str(model.seen[0]))
            self.assertIn(corrected, wire)
            item = Entry.objects.get()
            self.assertEqual((item.pk, item.kind, item.key, item.text), (old.pk, "preference", ADDRESS_KEY, corrected))
            self.assertEqual(item.source_message.content, "不对，发膏特")
            self.assertNotEqual(item.revision, old.revision)
            self.ask("你怎么称呼我？", "new-web-chat")
        self.assertIn(corrected, str(model.seen[-1]))
        self.assertNotIn("不对，发膏特", str(model.seen[-1]))
        self.assertNotIn("松子", str(model.seen[-1]))

    def test_ordinary_cleanup_merges_legacy_fragment_without_repeating_either_note(self):
        from kb.personal_memory import edit_entries
        self.ask("请叫我椰子", "previous-chat")
        canonical = Entry.objects.get()
        fragment = "不对，椰子"
        edit_entries(self.owner.pk, "add", {"kind": "preference", "text": fragment})
        edit_entries(self.owner.pk, "add", {"kind": "knowledge", "text": "工具台周五盘点。"})
        edit_entries(self.other.pk, "add", {"kind": "preference", "text": fragment})
        stale = Entry.objects.get(user=self.owner, text=fragment)
        model = ConversationModel(responses=[
            call("search_personal_memory", {"list_all": True}, "list"),
            call("save_personal_memory", {"action": "merge", "refs": ["M1", "M2"]}, "merge"),
            AIMessage(content="称呼只保留一条。"), AIMessage(content="椰子。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            wire = self.ask("把你记得的事理一理，重复的合在一起。", "tidy")
            self.assertIn("2 条记忆合并为一条", wire)
            self.assertEqual(wire.count('"memory_receipt": true'), 1)
            self.assertIn(str(stale.pk), Message.objects.get(conversation__thread_id="tidy", role="ai").personal_memory_refs)
            self.ask("还记得我叫什么吗？", "tidy")
        self.assertNotIn(fragment, str(model.seen[-1]))
        self.assertContains(self.client.get(reverse("accounts:agent_md")), canonical.text)
        self.assertNotContains(self.client.get(reverse("accounts:agent_md")), fragment)
        self.assertCountEqual(Entry.objects.filter(user=self.owner).values_list("text", flat=True),
                              [canonical.text, "工具台周五盘点。"])
        self.assertEqual(Entry.objects.get(pk=canonical.pk).revision, canonical.revision)
        self.assertTrue(Entry.objects.filter(user=self.other, text=fragment).exists())

    def test_rewrite_delete_and_list_pages_respect_owner_revisions_and_opt_out(self):
        from kb.memory_tools import make_memory_tools
        from kb.personal_memory import edit_entries, entry_snapshot
        conv = Conversation.objects.create(user=self.owner, thread_id="organize")
        msg = Message.objects.create(conversation=conv, role="user", content="帮我整理一下。")
        for i in range(23):
            edit_entries(self.owner.pk, "add", {"kind": "knowledge", "text": f"D-{i} 的备用钥匙在蓝柜。"})
        edit_entries(self.other.pk, "add", {"kind": "knowledge", "text": "其他账号的安排。"})
        reader, writer = make_memory_tools(self.owner.pk, conv.pk, msg.pk, msg.content, [])
        from langchain_core.utils.function_calling import convert_to_openai_tool
        exposed = convert_to_openai_tool(writer)["function"]["parameters"]["properties"]
        self.assertIn("statement", exposed)
        self.assertNotIn("quote", exposed)
        first = json.loads(reader.invoke({"list_all": True}))
        last = json.loads(reader.invoke({"list_all": True, "cursor": first["next_cursor"]}))
        all_notes = first["memories"] + last["memories"]
        self.assertEqual((len({n["text"] for n in all_notes}), last["next_cursor"]), (23, ""))
        self.assertFalse(any(n["text"] == "其他账号的安排。" for n in all_notes))
        row = all_notes[0]
        edited = row["text"].replace("的备用钥匙在蓝柜。", " 的备用钥匙存放在蓝色柜子里。")
        revised = json.loads(writer.invoke({"action": "rewrite", "refs": [row["ref"]], "statement": edited}))
        self.assertEqual(revised["memory"]["text"], edited)
        # A batch containing one stale revision cannot partially delete the other entry.
        invalid = json.loads(writer.invoke({"action": "delete", "refs": [all_notes[1]["ref"], row["ref"]]}))
        self.assertFalse(invalid["saved"])
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 23)
        self.assertTrue(json.loads(writer.invoke({"action": "delete", "refs": [revised["memory"]["ref"]]}))["saved"])
        peer = Entry.objects.get(user=self.other)
        foreign = make_memory_tools(self.owner.pk, conv.pk, msg.pk, msg.content, [entry_snapshot(peer)])[1]
        self.assertFalse(json.loads(foreign.invoke({"action": "delete", "refs": ["M1"]}))["saved"])
        protected = Message.objects.create(conversation=conv, role="user", content="这次别保存。")
        private = make_memory_tools(self.owner.pk, conv.pk, protected.pk, protected.content, [entry_snapshot(peer)])[1]
        self.assertFalse(json.loads(private.invoke({"statement": "新的长期约定。"}))["saved"])
        self.assertTrue(Entry.objects.filter(pk=peer.pk).exists())

    def test_model_can_save_an_open_ended_fact_and_answer_the_rest_of_the_same_turn(self):
        fact = "我们组每周三在青栎厅交接，值班领班主持。"
        question = fact + "能帮我写一句交接提醒吗？"
        self.assertIsNone(parse_teaching(question))
        model = ConversationModel(responses=[
            call("save_personal_memory", {"quote": fact, "kind": "knowledge"}, "teach"),
            AIMessage(content="周三请准时到青栎厅参加交接。"), AIMessage(content="由值班领班主持。"),
            AIMessage(content="请告诉我你们的安排。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            wire = self.ask(question, "desktop-semantic")
            saved = Entry.objects.get()
            self.assertIn('"tool": "save_personal_memory"', wire)
            self.assertEqual(wire.count('"memory_receipt": true'), 1)
            self.assertEqual((saved.text, saved.source_message.content), (fact, question))
            answer = Message.objects.get(role="ai")
            self.assertIn("已记入你的个人记忆", answer.content)
            self.assertIn("请准时", answer.content)
            self.assertEqual(answer.personal_memory_refs, {str(saved.pk): str(saved.revision)})
            self.login(self.owner)
            self.ask("碰头的时候由谁主持？", "web-followup")
            self.assertIn(fact, str(model.seen[-1]))
            self.assertContains(self.client.get(reverse("accounts:agent_md")), fact)
            self.login(self.other)
            self.ask("碰头的时候由谁主持？", "other-followup", user_id=self.owner.pk)
            self.assertNotIn(fact, str(model.seen[-1]))
        self.assertEqual(len(model.seen), 4)

    def test_model_corrects_one_detail_and_deleted_or_superseded_values_do_not_replay(self):
        fact = "我们每周三在木棉厅开例会。"
        correction = "换地方了，例会现在挪到山茶厅开，其他安排照旧。"
        updated = fact.replace("木棉厅", "山茶厅")
        model = ConversationModel(responses=[
            call("save_personal_memory", {"quote": fact}, "create"), AIMessage(content="收到。"),
            call("save_personal_memory", {"quote": "山茶厅", "replaces": "M1", "old_fragment": "木棉厅"}, "correct"),
            AIMessage(content="集合点已更新。"), AIMessage(content="山茶厅。"), AIMessage(content="请说明集合点。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            self.ask(fact, "semantic-update")
            original = Entry.objects.get()
            wire = self.ask(correction, "semantic-update")
            self.assertIn("已记入你的个人记忆", wire)
            entry = Entry.objects.get()
            self.assertEqual(entry.pk, original.pk)
            self.assertNotEqual(entry.revision, original.revision)
            self.assertEqual(entry.text, updated)
            self.assertContains(self.client.get(reverse("accounts:agent_md")), updated)
            self.ask("再告诉我集合点在哪里。", "semantic-update")
            self.assertIn(updated, str(model.seen[-1]))
            self.assertNotIn("木棉厅", str(model.seen[-1]))
            self.client.post(reverse("accounts:memory"), {"action": "delete", "id": entry.pk, "revision": entry.revision})
            self.ask("还记得集合点在哪里吗？", "semantic-update")
            self.assertNotIn("山茶厅", str(model.seen[-1]))

    def test_search_in_a_fresh_chat_is_verified_and_deletion_invalidates_both_clients_history(self):
        from kb.tests.test_memory_search import ARCHIVE, QUESTION, OTHER_NOTES, add_note, configure_fixture, native_embedding_fixture
        with native_embedding_fixture() as service:
            configure_fixture(service)
            old = add_note(self.owner, ARCHIVE)
            for text in OTHER_NOTES:
                add_note(self.owner, text)
            self.assertNotIn(ARCHIVE, [n["text"] for n in recall(self.owner.pk, QUESTION)])
            model = ConversationModel(responses=[
                call("search_personal_memory", {"query": QUESTION}, "paraphrase"),
                AIMessage(content="在北楼蓝柜。"), AIMessage(content="还需要你提供归档地点。")])
            verdict = ({"verdict": "pass", "issues": []}, {"input_tokens": 0, "output_tokens": 0})
            with (patch("kb.config.llm_settings", return_value={"qa_enhance": True}),
                  patch("kb.qa_steps.plan_query", return_value=("", {"input_tokens": 0, "output_tokens": 0})),
                  patch("kb.qa_steps.verify_answer", return_value=verdict) as verify,
                  patch("kb.agent._get_llm", return_value=model)):
                wire = self.ask(QUESTION, "desktop-look-up")
                self.assertIn('"tool": "search_personal_memory"', wire)
                self.assertNotIn('"memory_receipt": true', wire)
                self.assertIn(ARCHIVE, [note["text"] for note in verify.call_args.args[3]])
                self.assertEqual(Message.objects.get(role="ai").personal_memory_refs[str(old.pk)], str(old.revision))
                self.assertTrue(Message.objects.get(role="ai").verified)
                self.client.post(reverse("accounts:memory"), {"action": "delete", "id": old.pk, "revision": old.revision})
                self.ask("上次说放在哪里？", "desktop-look-up")
                self.assertNotIn("北楼蓝柜", str(model.seen[-1]))

    def test_write_preflight_exposes_an_older_note_without_receipt_then_commits_one_correction(self):
        from kb.tests.test_memory_search import ARCHIVE, OTHER_NOTES, add_note, configure_fixture, native_embedding_fixture
        new = "维修单办完后，那张纸改送南楼红柜。"
        with native_embedding_fixture() as service:
            configure_fixture(service)
            old = add_note(self.owner, ARCHIVE)
            for text in OTHER_NOTES:
                add_note(self.owner, text)
            self.assertNotIn(ARCHIVE, [n["text"] for n in recall(self.owner.pk, new)])
            model = ConversationModel(responses=[
                call("save_personal_memory", {"quote": new}, "candidate-review"),
                call("save_personal_memory", {"quote": new, "replaces": "R"+str(old.revision)}, "correct"),
                AIMessage(content=ARCHIVE+" 这条旧约定已更新，现在送南楼红柜。"), AIMessage(content="送南楼红柜。")])
            with (patch("kb.config.llm_settings", return_value={"qa_enhance": False}),
                  patch("kb.agent._get_llm", return_value=model)):
                wire = self.ask(new, "web-review")
                self.assertEqual(wire.count('"memory_receipt": true'), 1, wire)
                self.assertIn('"review_required": true', model.seen[1][-1].content)
                old.refresh_from_db()
                self.assertEqual(old.text, new)
                self.assertEqual(Entry.objects.filter(user=self.owner).count(), len(OTHER_NOTES)+1)
                self.ask("那张纸送哪里？", "web-review")
                self.assertNotIn(ARCHIVE, str(model.seen[-1]))
                self.assertIn(new, str(model.seen[-1]))

    def test_general_preference_tool_is_idempotent_and_available_in_verified_mode(self):
        fact = "我看巡检摘要习惯按楼层从高到低读。"
        arguments = {"quote": fact, "kind": "preference"}
        model = ConversationModel(responses=[call("save_personal_memory", arguments, "first"),
                                            call("save_personal_memory", arguments, "retry"), AIMessage(content="收到。")])
        usage = {"input_tokens": 0, "output_tokens": 0}
        with patch("kb.config.llm_settings", return_value={"qa_enhance": True}), patch("kb.agent._get_llm", return_value=model), patch(
                "kb.qa_steps.plan_query", new_callable=AsyncMock, return_value=(None, usage)), patch(
                "kb.qa_steps.verify_answer", new_callable=AsyncMock, return_value=({"verdict": "pass"}, usage)) as verifier:
            wire = self.ask(fact, "verified-memory")
        self.assertEqual(Entry.objects.get().kind, "preference")
        self.assertEqual(wire.count('"memory_receipt": true'), 1)
        self.assertTrue(Message.objects.get(role="ai").verified)
        self.assertEqual(verifier.call_args.args[3][0]["text"], fact)

    def test_parallel_writes_to_one_turn_each_receive_a_committed_receipt(self):
        facts = ["夜班钥匙一直由值班组长保管。", "我们习惯按库位号排列补货单。"]
        calls = [call("save_personal_memory", {"quote": fact}, f"save-{i}").tool_calls[0]
                 for i, fact in enumerate(facts)]
        model = ConversationModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            wire = self.ask("".join(facts), "two-facts")
        self.assertCountEqual(Entry.objects.values_list("text", flat=True), facts,
                              [m.content for messages in model.seen for m in messages if m.type == "tool"])
        self.assertEqual(wire.count('"memory_receipt": true'), 2, wire)
        self.assertNotIn("event: error", wire)
        answer = Message.objects.get(role="ai")
        self.assertEqual(answer.completion_status, "complete")
        self.assertEqual(len(answer.personal_memory_refs), 2, (wire, answer.failure_reason))

    def test_tool_cannot_save_invented_content_or_write_through_another_user_or_stale_ref(self):
        from kb.memory_tools import make_memory_tool
        from kb.personal_memory import entry_snapshot
        conv = Conversation.objects.create(user=self.owner, thread_id="own-scope")
        fact = "值班台账每季度交给档案室。"
        source = Message.objects.create(conversation=conv, role="user", content=fact)
        for actor, text, quote in [(self.owner, fact, "附件里提到的内容"), (self.other, fact, fact),
                                   (self.owner, "来自另一轮的原话", "另一轮")]:
            writer = make_memory_tool(actor.pk, conv.pk, source.pk, text, [])
            self.assertIs(json.loads(writer.invoke({"quote": quote}))["saved"], False)
        self.assertFalse(Entry.objects.exists())
        tool = make_memory_tool(self.owner.pk, conv.pk, source.pk, fact, [])
        self.assertIs(json.loads(tool.invoke({"quote": fact}))["saved"], True)
        saved = Entry.objects.get()
        new = Message.objects.create(conversation=conv, role="user", content="交给资料室。")
        writer = make_memory_tool(self.owner.pk, conv.pk, new.pk, new.content, [entry_snapshot(saved)])
        self.client.post(reverse("accounts:memory"), {"action": "edit", "id": saved.pk, "revision": saved.revision,
                                                     "kind": "knowledge", "text": "已由档案中心统一收取。"})
        self.assertIs(json.loads(writer.invoke({"quote": "资料室", "replaces": "M1", "old_fragment": "档案室"}))["saved"], False)
        self.assertEqual(Entry.objects.get().text, "已由档案中心统一收取。")
        private = Message.objects.create(conversation=conv, role="user", content=fact + "这条别记。")
        writer = make_memory_tool(self.owner.pk, conv.pk, private.pk, private.content, [])
        self.assertIs(json.loads(writer.invoke({"quote": fact}))["saved"], False)

    def test_chat_shares_memory_across_threads_and_honors_corrections_and_deletion(self):
        old = "蓝湾飞舟二号站台"
        new = "蓝湾飞舟二号车"
        with patch("kb.config.llm_settings", side_effect=AssertionError("a memory-only turn requested an LLM")):
            receipt = self.ask("我们班把" + old + "叫作蓝二", "web-teach")
            self.assertIn("已记入", receipt)
            self.assertIn("event: done", receipt)
            self.ask("我们班把" + old + "叫作蓝二", "web-teach")
            self.assertEqual(Entry.objects.filter(user=self.owner).count(), 1)
        fake = ConversationModel(responses=[AIMessage(content=old), AIMessage(content=new), AIMessage(content="请说明这个简称。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=fake):
            self.assertIn(old, self.ask("蓝二指什么？", "desktop-ask"))
            self.assertIn(old, str(fake.seen[-1]))
            conv = Conversation.objects.get(thread_id="desktop-ask")
            self.assertTrue(conv.agent_context["personal_memory_refs"])
            self.assertNotIn("当前账号的个人记忆", str(conv.agent_context["messages"]))
            self.ask("以后我说蓝二就是" + new, "web-teach")
            self.assertEqual(Entry.objects.count(), 1)
            self.assertIn(new, self.ask("蓝二现在指什么？", "desktop-ask"))
            self.assertNotIn(old, str(fake.seen[-1]))
            self.assertIn(new, str(fake.seen[-1]))
            self.ask("忘记蓝二", "web-teach")
            self.ask("蓝二指什么？", "desktop-ask")
        self.assertNotIn(new, str(fake.seen[-1]))
        self.assertFalse(Entry.objects.exists())
        self.assertEqual(conversation_history(Conversation.objects.get(thread_id="web-teach"), self.owner), ({}, []))

    def test_other_account_never_receives_personal_context_and_cannot_write_through_someone_elses_thread(self):
        self.ask("记住：蓝二指木兰站", "mine")
        self.login(self.other)
        fake = ConversationModel(responses=[AIMessage(content="请说明简称。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance":False}), patch("kb.agent._get_llm", return_value=fake):
            self.ask("蓝二指什么？", "other", user_id=self.owner.pk, use_personal_memory="true")
        self.assertNotIn("木兰站", str(fake.seen))
        response = self.client.post(reverse("kb:stream"), {"message":"忘记蓝二", "thread_id":"mine"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Entry.objects.get().user_id, self.owner.pk)
        self.assertContains(self.client.get(reverse("kb:ask") + "?embed=1"), reverse("accounts:memory"))

    def test_forgetting_a_note_keeps_earlier_unrelated_answers_available(self):
        fake = ConversationModel(responses=[AIMessage(content="工单 P-273 已登记。"), AIMessage(content="金竹集合点")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance":False}), patch("kb.agent._get_llm", return_value=fake):
            self.ask("这个工单编号叫 P-273。", "with-history")
            self.ask("记住：蓝二指金竹集合点。", "notes")
            self.ask("蓝二在哪里？", "with-history")
        self.ask("忘记蓝二", "notes")
        context, history = conversation_history(Conversation.objects.get(thread_id="with-history"), self.owner)
        self.assertEqual(context, {})
        self.assertIn("P-273", str(history))
        self.assertNotIn("金竹集合点", str(history))

    def test_changing_one_term_preserves_the_rest_of_the_note(self):
        model = ConversationModel(responses=[
            call("save_personal_memory", {"statement": "我们夜班在松林厅碰头。"}, "save-meeting"), AIMessage(content="收到。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            self.ask("记住，碰头的事，我们夜班的话是在松林厅。", "terms")
        self.ask("把记忆里的松林厅改成云杉厅", "terms")
        self.assertEqual(Entry.objects.get().text, "我们夜班在云杉厅碰头。")
        self.ask("记住：蓝二指老站台", "terms")
        self.ask("把记忆里的蓝二改成新站台", "terms")
        self.assertEqual(recall(self.owner.pk, "蓝二是哪里？")[0]["text"], "蓝二指新站台")

    def test_unprompted_correction_replaces_one_mapping_and_follows_the_account_to_a_new_chat(self):
        with patch("kb.config.llm_settings", side_effect=AssertionError("teaching should not request a model")):
            self.ask("蓝湾飞舟二号站台简称蓝二。", "desktop")
            original = Entry.objects.get()
            reply = self.ask("不对，蓝二指的是蓝湾飞舟二号车，不是二号站台。", "desktop")
            self.assertIn("已记入", reply)
            self.assertIn("蓝湾飞舟二号车", reply)
            self.assertNotIn("站台", reply)
        updated = Entry.objects.get()
        self.assertEqual(updated.pk, original.pk)
        self.assertNotEqual(updated.revision, original.revision)
        self.assertEqual(updated.source_message.conversation.thread_id, "desktop")
        self.assertNotContains(self.client.get(reverse("accounts:agent_md")), "站台")
        model = ConversationModel(responses=[AIMessage(content="按你的约定，是蓝湾飞舟二号车。")])
        with patch("kb.config.llm_settings",return_value={"qa_enhance":False}), patch("kb.agent._get_llm",return_value=model):
            self.ask("蓝二是指哪个设备？", "new-web-chat")
        self.assertIn("蓝湾飞舟二号车", str(model.seen[0]))
        self.assertNotIn("站台", str(model.seen[0]))

    def test_elliptical_correction_uses_the_last_question_and_is_available_to_a_pronoun_followup(self):
        model = ConversationModel(responses=[AIMessage(content="蓝二指旧站台。"), AIMessage(content="青松二号车。")])
        with patch("kb.config.llm_settings",return_value={"qa_enhance":False}), patch("kb.agent._get_llm",return_value=model):
            self.ask("按我保存的班组叫法，蓝二指哪台设备？", "same")
            self.assertIn("已记入", self.ask("不对，不是旧站台，是青松二号车。", "same"))
            self.ask("那它呢？", "same")
        self.assertEqual(Entry.objects.get().text, "蓝二指青松二号车")
        latest = [m.content for m in model.seen[-1] if m.type == "system" and "【当前账号的个人记忆】" in m.content]
        self.assertIn("青松二号车", str(latest))
        self.assertNotIn("旧站台", str(latest))

    def test_renaming_a_nickname_repairs_legacy_notes_and_preserves_other_equipment(self):
        from hashlib import sha256
        old = "青杉转盘的简称是青盘"
        legacy = Entry.objects.create(user=self.owner, text=old, key=sha256(("text:" + old).encode()).hexdigest())
        self.ask("青杉转盘的简称不是青盘，是杉盘。", "rename")
        legacy.refresh_from_db()
        self.assertEqual(legacy.text, "杉盘指青杉转盘")
        # The same rejected word now genuinely belongs to a different piece of equipment.
        self.ask("青盘是青龙转盘的简称。", "second-name")
        self.ask("青杉转盘的简称是杉盘，不是青盘。", "rename")
        self.assertCountEqual(Entry.objects.values_list("text", flat=True), ["杉盘指青杉转盘","青盘指青龙转盘"])

    def test_the_previous_answer_can_locate_the_users_device_but_cannot_supply_new_personal_facts(self):
        model = ConversationModel(responses=[AIMessage(content="青杉转盘的简称是青盘。"),
                                            AIMessage(content="海湾转盘的简称是湾盘。")])
        with patch("kb.config.llm_settings",return_value={"qa_enhance":False}), patch("kb.agent._get_llm",return_value=model):
            self.ask("帮我看看青杉转盘的资料。", "anchored")
            self.ask("不对，简称不是青盘，是杉盘。", "anchored")
            self.ask("说个例子", "unanchored")
            self.assertNotIn("已记入", self.ask("不对，简称不是湾盘，是海盘。", "unanchored"))
        self.assertEqual(Entry.objects.get().text, "杉盘指青杉转盘")

    def test_correcting_the_nickname_without_repeating_the_old_one_only_replaces_an_unambiguous_entry(self):
        self.ask("青杉转盘简称青盘。", "single")
        self.ask("青杉转盘的简称你写错了，应该叫杉盘。", "single")
        self.assertEqual(Entry.objects.get().text, "杉盘指青杉转盘")
        self.ask("青杉转盘简称木盘。", "synonym")
        reply = self.ask("纠正一下，青杉转盘的简称是旋盘。", "many")
        self.assertIn("多个简称", reply)
        self.assertEqual(Entry.objects.count(), 2)
        self.ask("青杉转盘的简称从木盘改为旋盘。", "many")
        self.assertCountEqual(Entry.objects.values_list("text", flat=True), ["杉盘指青杉转盘", "旋盘指青杉转盘"])

    def test_speculation_ordinary_fact_corrections_and_ambiguous_names_do_not_create_memory(self):
        model = ConversationModel(responses=[AIMessage(content="请再说明。")])
        with patch("kb.config.llm_settings",return_value={"qa_enhance":False}), patch("kb.agent._get_llm",return_value=model):
            for text in ["假设「蓝二」是试车机的简称。", "手册里说蓝二指试车机。", "蓝二指试车机吗？",
                         "我们班把试车机叫作蓝二，但不要保存。", "主泵温度是多少？", "不对，不是八十度，是九十度。",
                         "这个报警是什么原因？", "不对，是断线。", "举例来说，蓝二指哪台设备？", "不对，是蓝湾二号车。"]:
                self.assertNotIn("已记入", self.ask(text, "ordinary"))
            self.ask("青杉转盘和海湾飞舟的简称分别是什么？", "ambiguous")
            self.assertNotIn("已记入", self.ask("不对，简称是青湾。", "ambiguous"))
            self.ask("蓝二指哪个设备？", "one-thread")
            self.assertNotIn("已记入", self.ask("不对，是青松二号车。", "another-thread"))
        self.assertFalse(Entry.objects.exists())

    def test_a_correction_and_followup_question_are_both_processed(self):
        model = ConversationModel(responses=[AIMessage(content="杉盘是青杉转盘。")])
        with patch("kb.config.llm_settings",return_value={"qa_enhance":False}), patch("kb.agent._get_llm",return_value=model):
            wire = self.ask("更正一下，杉盘指的是青杉转盘。然后告诉我杉盘指什么？", "mixed-correction")
        self.assertIn("已记入", wire)
        self.assertIn("杉盘是青杉转盘", wire)
        self.assertEqual(model.seen[0][-1].content, "然后告诉我杉盘指什么？")

    def test_response_preferences_apply_to_unrelated_questions_and_keep_handbooks_separate(self):
        model = ConversationModel(responses=[
            call("save_personal_memory", {"statement": "请用项目符号回答。", "kind": "preference"}, "style"),
            AIMessage(content="记下了。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model):
            self.ask("以后回答都用项目符号。", "web-preference")
        self.assertEqual(Entry.objects.get().kind, "preference")
        fake = ConversationModel(responses=[AIMessage(content="请提供工单编号。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance":False}), patch("kb.agent._get_llm", return_value=fake):
            self.ask("今天有几份工单？", "desktop-report")
        self.assertIn("项目符号", str(fake.seen[0]))
        self.assertEqual(Message.objects.filter(role="ai").last().citations, [])

    def test_mixed_teaching_answers_remaining_question_and_checks_private_source_in_enhanced_mode(self):
        fake = ConversationModel(responses=[AIMessage(content="按你保存的约定，蓝二是云杉站。")])
        usage = {"input_tokens": 0, "output_tokens": 0}
        with patch("kb.config.llm_settings", return_value={"qa_enhance":True}), patch("kb.agent._get_llm", return_value=fake), patch(
                "kb.qa_steps.plan_query", new_callable=AsyncMock, return_value=(None,usage)), patch(
                "kb.qa_steps.verify_answer", new_callable=AsyncMock, return_value=({"verdict":"pass"}, usage)) as verifier:
            wire = self.ask("记住：蓝二指云杉站。蓝二是哪里？", "mixed")
        self.assertIn("已记入", wire)
        self.assertIn("按你保存的约定", wire)
        self.assertEqual(verifier.call_args.args[1], "蓝二是哪里？")
        self.assertEqual(verifier.call_args.args[3][0]["kind"], "personal_memory")
        response = Message.objects.get(role="ai")
        self.assertTrue(response.verified)
        self.assertEqual(response.citations, [])
        self.assertIn("已记入", response.content)
        source = Entry.objects.get()
        self.assertEqual(source.source_message_id, Message.objects.get(role="user").pk)
        Conversation.objects.get(thread_id="mixed").delete()
        source.refresh_from_db()
        self.assertIsNone(source.source_message_id)


class MemoryBrowserTests(StaticLiveServerTestCase):
    def test_organize_button_runs_the_chat_tools_and_refreshes_entries(self):
        import socket
        from threading import Thread
        import uvicorn
        from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
        from django.core.asgi import get_asgi_application
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        from kb.personal_memory import edit_entries
        user = get_user_model().objects.create_user("organize-browser")
        self.client.force_login(user)
        canonical = "请称呼我为「凌云」。"
        edit_entries(user.pk, "add", {"kind": "preference", "text": canonical})
        edit_entries(user.pk, "add", {"kind": "preference", "text": "不对，凌云"})
        # The chat producer continues on the ASGI loop after the view returns its stream.
        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        origin = f"http://localhost:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(ASGIStaticFilesHandler(get_asgi_application()), lifespan="off", log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        model = ConversationModel(responses=[
            call("search_personal_memory", {"list_all": True}, "list"),
            call("save_personal_memory", {"action": "merge", "refs": ["M1", "M2"]}, "merge"),
            AIMessage(content="称呼已整理。")])
        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), patch("kb.agent._get_llm", return_value=model), sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context()
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                                      "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                                      "url": origin}])
                page = context.new_page()
                page.goto(origin + reverse("accounts:memory"))
                page.get_by_role("button", name="整理记忆").click()
                expect(page.locator(".memory-text")).to_have_text([canonical], timeout=15000)
                expect(page.locator("#memoryStatus")).to_contain_text("合并为一条")
                expect(page.locator("body")).not_to_contain_text("agent.md")
            finally:
                browser.close()
        message = Message.objects.get(role="user", conversation__user=user)
        self.assertIn("整理", message.content)
        self.assertNotIn("agent.md", message.content)

    def test_another_signed_in_session_can_edit_a_note_created_on_the_web(self):
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        user = get_user_model().objects.create_user("memory-browser")
        sessions = []
        for _ in range(2):
            client = Client()
            client.force_login(user)
            sessions.append(client.cookies[settings.SESSION_COOKIE_NAME].value)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                pages = []
                for cookie in sessions:
                    context = browser.new_context(viewport={"width":500,"height":790})
                    context.add_cookies([{"name":settings.SESSION_COOKIE_NAME,"value":cookie,"url":self.live_server_url}])
                    pages.append(context.new_page())
                web, embedded = pages
                web.goto(self.live_server_url + reverse("accounts:profile"))
                web.get_by_role("link", name="我的记忆").click()
                web.locator("#memoryAdd textarea").fill("夜班在松林厅碰头。")
                web.locator("#memoryAdd button").click()
                expect(web.locator(".memory-text")).to_have_text("夜班在松林厅碰头。")
                web.locator(".memory-entry summary").click()
                web.locator(".memory-entry textarea").fill("旧页面上的草稿")

                embedded.goto(self.live_server_url + reverse("kb:ask") + "?embed=1")
                with embedded.expect_popup() as popup:
                    embedded.get_by_role("link", name="我的记忆").click()
                memory = popup.value
                memory.locator(".memory-entry summary").click()
                memory.locator(".memory-entry textarea").fill("夜班在云杉厅碰头。")
                memory.locator('[value="edit"]').click()
                expect(memory.locator(".memory-text")).to_have_text("夜班在云杉厅碰头。")
                web.locator('[value="edit"]').click()
                expect(web.locator("#memoryRefresh")).to_be_visible()
                expect(web.locator(".memory-entry textarea")).to_have_value("旧页面上的草稿")
                web.locator("#memoryRefresh").click()
                expect(web.locator(".memory-text")).to_have_text("夜班在云杉厅碰头。")
                with web.expect_download() as result:
                    web.locator('a[download="agent.md"]').click()
                self.assertEqual(result.value.suggested_filename, "agent.md")
                self.assertIn("夜班在云杉厅碰头。", result.value.path().read_text())

                web.locator(".memory-entry summary").click()
                web.locator('[value="delete"]').click()
                expect(web.locator(".memory-empty")).to_be_visible()
                memory.reload()
                expect(memory.locator(".memory-empty")).to_be_visible()
            finally:
                browser.close()
