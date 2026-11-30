from __future__ import annotations

"""记忆纠正应一次写入，首轮上下文按账号隔离。"""

import asyncio
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from langchain_core.messages import AIMessage

from kb.memory_address import ADDRESS_KEY
from kb.memory_tools import make_memory_tools
from kb.models import Conversation, KnowledgeBase, Message, PersonalMemoryEntry as Entry
from kb.personal_memory import catalog_revisions, edit_entries, entry_snapshot
from kb.prompt_context import CATALOG_END, CATALOG_START, MEMORY_CHARS, MEMORY_END, MEMORY_LIMIT, MEMORY_START, memory_context, memory_prompt
from kb.tests.test_conversation_context import ConversationModel, call


class MemoryOneShotTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("one-shot-owner")
        self.other = get_user_model().objects.create_user("one-shot-other")
        self.chat = Conversation.objects.create(user=self.owner, thread_id="one-shot")
        self.source = Message.objects.create(conversation=self.chat, role="user",
            content="那个称呼是我叫助手的，不是让助手这样称呼我。请纠正原来的记忆。")
        self.corrected = "用户将助手称为「脑残」；助手不要用这个称呼称呼用户。"

    def add(self, text: str, kind: str = "knowledge", owner=None) -> Entry:
        owner = owner or self.owner
        edit_entries(owner.pk, "add", {"text": text, "kind": kind})
        return Entry.objects.get(user=owner, text=text)

    def writer(self, notes: list[dict], **kwargs):
        return make_memory_tools(self.owner.pk, self.chat.pk, self.source.pk,
                                 self.source.content, notes, **kwargs)[1]

    def test_misclassified_preferred_name_can_be_rewritten_in_one_call(self):
        old = self.add("请称呼我为「脑残」。", "preference")
        writer = self.writer([entry_snapshot(old)])
        result = json.loads(writer.invoke({"action": "rewrite", "refs": ["M1"],
                                          "statement": self.corrected}))
        self.assertTrue(result["saved"], result)
        old.refresh_from_db()
        self.assertEqual(old.text, self.corrected)
        self.assertNotEqual(old.key, ADDRESS_KEY)
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 1)

    def test_correction_can_change_kind_and_does_not_remove_a_different_legacy_name(self):
        import hashlib
        old = self.add("请称呼我为「脑残」。", "preference")
        legacy = Entry.objects.create(user=self.owner, text="请称呼我为「林工」。", kind="preference",
            key=hashlib.sha256(b"legacy-user-name").hexdigest())
        writer = self.writer([entry_snapshot(old)])
        for _ in range(2):
            result = json.loads(writer.invoke({"replaces": "M1", "statement": self.corrected, "kind": "knowledge"}))
            self.assertTrue(result["saved"], result)
        old.refresh_from_db()
        self.assertEqual((old.text, old.kind), (self.corrected, "knowledge"))
        self.assertTrue(Entry.objects.filter(pk=legacy.pk).exists())

    def test_merge_fixes_the_subject_and_removes_the_conflicting_entry_in_one_call(self):
        old = self.add("请称呼我为「脑残」。", "preference")
        correct = self.add(self.corrected)
        peer = self.add("请称呼我为「脑残」。", "preference", self.other)
        result = json.loads(self.writer([entry_snapshot(old), entry_snapshot(correct)]).invoke({
            "action": "merge", "refs": ["M1", "M2"], "statement": self.corrected, "kind": "knowledge"}))
        self.assertTrue(result["saved"], result)
        self.assertEqual(result["memory"]["text"], self.corrected)
        self.assertEqual(list(Entry.objects.filter(user=self.owner).values_list("pk", flat=True)), [correct.pk])
        self.assertTrue(Entry.objects.filter(pk=peer.pk).exists())

    def test_complete_injected_catalog_allows_a_new_fact_without_search_or_retry(self):
        old = self.add("我们周一在东楼交接。")
        writer = self.writer([entry_snapshot(old)], catalog_complete=True)
        with patch("kb.memory_tools.search_memories", side_effect=AssertionError("already injected")):
            for text in ("备用钥匙由夜班保管。", "周五盘点工具。"):
                result = json.loads(writer.invoke({"statement": text, "separate": True}))
                self.assertTrue(result["saved"], result)
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 3)

    def test_concurrent_catalog_change_still_requires_review_before_creating(self):
        from kb.memory_search import SearchResult
        old = self.add("我们周一在东楼交接。")
        writer = self.writer([entry_snapshot(old)], catalog_complete=True)
        new = self.add("备用钥匙由夜班保管。")
        with patch("kb.memory_tools.search_memories", return_value=SearchResult(
                [entry_snapshot(new)], catalog_revisions(self.owner.pk), "keyword")):
            result = json.loads(writer.invoke({"statement": "钥匙由早班保管。", "separate": True}))
        self.assertTrue(result["review_required"], result)
        self.assertFalse(result["saved"])
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 2)

    def test_transient_catalog_read_lock_is_retried_inside_one_tool_invocation(self):
        from django.db import OperationalError
        old = self.add("我们周一在东楼交接。")
        writer = self.writer([entry_snapshot(old)], catalog_complete=True)
        with (patch("kb.memory_tools.catalog_revisions", side_effect=[OperationalError("database table is locked"), {old.revision}]) as reads,
              patch("kb.db_retry.time.sleep")):
            result = json.loads(writer.invoke({"statement": "周五盘点工具。", "separate": True}))
        self.assertTrue(result["saved"], result)
        self.assertEqual(reads.call_count, 2)

    def test_first_context_is_bounded_and_never_contains_another_accounts_memory(self):
        name = self.add("请称呼我为「林工」。", "preference")
        for index in range(40):
            self.add(f"编号 {index} 的长期安排：" + "工作约定。" * 170)
        self.add("另一个账号的秘密", owner=self.other)
        notes, complete, total = memory_context(self.owner.pk, "你好")
        self.assertFalse(complete)
        self.assertEqual(total, 41)
        self.assertLessEqual(len(notes), MEMORY_LIMIT)
        self.assertEqual(notes[0]["entry_id"], str(name.pk))
        prompt = memory_prompt(notes, complete, total)
        self.assertLess(len(prompt), MEMORY_CHARS + 1000)
        self.assertNotIn("另一个账号的秘密", prompt)


def prompt_data(prompt: str, start: str, end: str) -> dict:
    return json.loads(prompt.split(start, 1)[1].split(end, 1)[0])


class FirstRequestMemoryTests(TransactionTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("first-prompt-owner")
        self.other = get_user_model().objects.create_user("first-prompt-other")
        self.client.force_login(self.owner)
        self.async_client.cookies = self.client.cookies

    def ask(self, text: str, thread: str = "first-prompt") -> str:
        async def turn():
            response = await self.async_client.post(reverse("kb:stream"), {"message": text, "thread_id": thread})
            self.assertEqual(response.status_code, 200)
            return b"".join([chunk async for chunk in response.streaming_content]).decode()
        return asyncio.run(turn())

    def test_first_model_request_includes_all_small_memories_in_system_not_user_history(self):
        for index in range(7):
            edit_entries(self.owner.pk, "add", {"text": f"编号 K-{index} 的钥匙归夜班保管。", "kind": "knowledge"})
        edit_entries(self.other.pk, "add", {"text": "PEER_PRIVATE_FACT", "kind": "knowledge"})
        library = KnowledgeBase.objects.create(name="首轮手册目录", slug="first-manual")
        model = ConversationModel(responses=[AIMessage(content="已经列出当前安排。")])
        with (patch("kb.config.llm_settings", return_value={"qa_enhance": False}),
              patch("kb.agent._get_llm", return_value=model),
              patch("kb.memory_tools.search_memories", side_effect=AssertionError("no lookup needed"))):
            wire = self.ask("我有哪些长期安排？")
        self.assertEqual(len(model.seen), 1)
        system = model.seen[0][0]
        self.assertEqual(system.type, "system")
        memory = prompt_data(system.content, MEMORY_START, MEMORY_END)
        self.assertTrue(memory["complete"])
        self.assertEqual(len(memory["memories"]), 7)
        self.assertTrue(all(row["ref"] and row["category"] for row in memory["memories"]))
        catalog = prompt_data(system.content, CATALOG_START, CATALOG_END)
        self.assertIn(library.slug, [row["kb_slug"] for row in catalog["libraries"]])
        self.assertNotIn("PEER_PRIVATE_FACT", str(model.seen))
        self.assertFalse(any(MEMORY_START in str(message.content) for message in model.seen[0][1:]))
        self.assertNotIn('"tool": "search_personal_memory"', wire)
        context = Conversation.objects.get(thread_id="first-prompt").agent_context
        self.assertNotIn(MEMORY_START, str(context.get("messages")))

    def test_single_correction_tool_call_reclassifies_the_nickname_and_returns_a_receipt(self):
        edit_entries(self.owner.pk, "add", {"text": "请称呼我为「脑残」。", "kind": "preference"})
        old = Entry.objects.get(user=self.owner)
        statement = "用户将助手称为「脑残」；助手不要用这个称呼称呼用户。"
        model = ConversationModel(responses=[call("save_personal_memory", {
            "action": "rewrite", "refs": ["M1"], "statement": statement, "kind": "knowledge"}, "correct-subject"),
            AIMessage(content="已纠正。")])
        with (patch("kb.config.llm_settings", return_value={"qa_enhance": False}),
              patch("kb.agent._get_llm", return_value=model)):
            wire = self.ask("你理解反了，那个昵称是我叫你的，别这样称呼我。")
        self.assertEqual(len(model.seen), 2)
        self.assertIn('"memory_receipt": true', wire)
        old.refresh_from_db()
        self.assertEqual((old.text, old.kind), (statement, "knowledge"))
        self.assertNotEqual(old.key, ADDRESS_KEY)
        self.assertEqual(Entry.objects.filter(user=self.owner).count(), 1)
