"""Exercise ordinary chat all the way through persisted cards, approvals and resumable previews."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from langchain_core.messages import AIMessage

from kb import chat_intent
from kb.models import (ConnectorDraft, Conversation, FeedReportPlan, FeedRun, KnowledgeFeed,
                       Message, PersonalMCPConnection)


@override_settings(FEED_REPORT_PUBLIC_BASE="https://app.example.test")
class InlineTaskTests(TransactionTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("creator")
        self.client.force_login(self.user)
        self.async_client.cookies = self.client.cookies
        self.model = AsyncMock()
        self.enterContext(patch("kb.agent._get_llm", return_value=self.model))
        self.enterContext(patch("kb.config.llm_settings", return_value={"qa_enhance": True}))
        self.enterContext(patch("kb.agent._build_agent", side_effect=AssertionError("unexpected RAG")))
        self.run = self.enterContext(patch("kb.collector_api.start_async"))
        self.collect = self.enterContext(patch("kb.collector_api.start_feed"))
        self.history = reverse("kb:conv_messages", args=["task"])

    def send(self, text, action, **details):
        async def consume():
            response = await self.async_client.post(reverse("kb:stream"), {"thread_id": "task", "message": text})
            self.assertEqual(response.status_code, 200)
            return b"".join([chunk async for chunk in response.streaming_content]).decode()

        self.model.ainvoke.return_value = AIMessage(content=json.dumps({"action": action, **details}))
        stream = asyncio.run(consume())
        self.assertNotIn("event: error", stream)
        answer = Message.objects.filter(role="ai").latest("pk")
        self.assertTrue(answer.verified)
        if "event: automation" in stream:
            info = json.loads(stream.split("event: automation\ndata: ")[-1].split("\n")[0])
            self.assertTrue(info["inline"])
            self.assertEqual(self.client.get(self.history).json()["messages"][-1]["automation"], info)
            return info
        return answer.content

    def test_late_source_and_followup_keep_original_request_and_overwrite_no_active_task(self):
        text = "每天自动采集库存和价格，库存低于10件提醒我，带上Digest"
        ask = self.send(text, "collect", deliver=True, digest=True, api_url="https://invented.example.test")
        self.assertFalse(ask["draft"])
        self.run.assert_not_called()
        self.assertNotIn("invented", Message.objects.latest("pk").content)
        url = "https://inventory.example.test/list"
        card = self.send(url, "continue", deliver=True, digest=True, api_url="https://invented.example.test")
        first = ConnectorDraft.objects.get()
        self.assertEqual(first.prompt, text + "\n" + url)
        self.assertEqual(first.api_url, url)
        self.assertEqual(card["draft"], str(first.pk))
        self.assertIn("next_url", card)
        self.run.assert_called_once_with(first.pk)
        self.assertIn("生成", self.send("不要忘记单价", "continue"))
        self.run.assert_called_once()
        first.status = "needs_info"
        first.save()
        reply = self.send("每天下午三点，单价按人民币", "continue")
        updated = ConnectorDraft.objects.get(parent=first)
        self.assertEqual(updated.feedback, "每天下午三点，单价按人民币")
        self.assertEqual(reply["draft"], str(updated.pk))
        self.assertIn("next_url", reply)
        messages = self.client.get(self.history).json()["messages"]
        self.assertFalse(messages[3]["automation"]["inline_latest"])
        self.assertNotIn("next_url", messages[3]["automation"])
        self.assertFalse(KnowledgeFeed.objects.exists() or FeedReportPlan.objects.exists())

    def test_delivery_preview_waits_for_first_ingest_deduplicates_and_never_approves_report(self):
        card = self.send("每天采集 https://items.example.test/stock，数量低于10就发给我，带上Digest",
                         "collect", deliver=True, digest=True)
        job = ConnectorDraft.objects.get()
        self.assertEqual(self.client.post(card["next_url"]).status_code, 404)
        job.spec = {"name": "库存", "url": job.api_url, "cron": "0 7 * * *"}
        job.status = "ready"
        job.save()
        self.assertFalse(KnowledgeFeed.objects.exists())
        with patch("kb.collector_api.check_spec", return_value=job.spec):
            result = self.client.post(reverse("kb:connector_enable", args=[job.pk]), {}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.collect.assert_called_once()
        self.assertEqual(self.client.post(card["next_url"]).status_code, 400)
        FeedRun.objects.update(status="completed")
        response = self.client.post(card["next_url"])
        self.assertEqual(response.status_code, 200, response.content)
        second = response.json()["automation"]
        self.assertNotIn("next_url", second)
        self.assertEqual(self.client.post(card["next_url"]).json()["automation"], second)
        self.assertEqual(self.client.get(self.history).json()["messages"][-1]["automation"], second)
        report = ConnectorDraft.objects.get(parent=job)
        self.assertTrue(report.report_only and report.digest_requested)
        self.assertIn("低于10", report.feedback)
        self.assertEqual(self.run.call_count, 2)
        self.assertFalse(FeedReportPlan.objects.filter(enabled=True).exists())
        self.assertEqual(KnowledgeFeed.objects.count(), 1)
        report.status = "needs_info"
        report.save()
        followup = self.send("微信发给我，去掉摘要", "continue", deliver=True, digest=False)
        child = ConnectorDraft.objects.get(pk=followup["draft"])
        self.assertEqual(child.parent, report)
        self.assertTrue(child.report_only)
        self.assertFalse(child.digest_requested)
        self.client.force_login(get_user_model().objects.create_user("other"))
        self.assertEqual(self.client.post(card["next_url"]).status_code, 404)
        self.assertEqual(self.client.get(self.history).status_code, 404)

    def test_mcp_and_secret_protection_before_persistence_and_model(self):
        response = self.client.post(reverse("kb:stream"), {
            "thread_id": "task", "message": "每天从 https://data.example.test?token=secret-value 拉取会议记录"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "credential_in_chat")
        self.assertFalse(Conversation.objects.exists())
        self.model.ainvoke.assert_not_called()
        mcp = PersonalMCPConnection.objects.create(user=self.user, name="Meetings", url="https://private.example.test")
        card = self.send("每天从 Meetings 拉取开会纪要", "collect", mcp_name="Meetings")
        self.assertNotIn(mcp.url, str(self.model.ainvoke.await_args))
        self.assertNotIn(mcp.url, json.dumps(card))
        self.assertEqual(ConnectorDraft.objects.get().mcp_connection_id, mcp.pk)
        response = self.client.post(reverse("kb:stream"), {"thread_id": "task", "message": "密码：plain-value"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Message.objects.filter(content__contains="plain-value").exists())

    def test_unrelated_task_does_not_inherit_pending_request(self):
        self.send("每天自动采集销售数字，发我微信摘要", "collect", deliver=True, digest=True)
        self.send("改做另一个任务，每周采集 https://inventory.example.test/stock 的库存", "collect", deliver=False)
        job = ConnectorDraft.objects.get()
        self.assertNotIn("销售", job.prompt)
        self.assertFalse(job.collect_then_deliver)

    def test_cancel_pending_source_and_ordinary_chat_are_not_collection(self):
        self.send("帮我建个自动数据引擎", "collect")
        self.assertIn("退出", self.send("算了", "continue"))
        self.assertNotIn("collection_answer", Conversation.objects.get().agent_context)
        self.assertFalse(ConnectorDraft.objects.exists())
        cfg = {"user_id": 1, "conversation_id": "c", "user_message_id": 1, "answer_id": 2, "llm": {}}
        for text in ("帮我看下追踪表", "如何设置自动采集？", "不要采集 https://example.test",
                     "每天把项目进度发给我", "这个自动引擎是什么意思"):
            self.assertFalse(chat_intent.candidate({**cfg, "memory_input": text, "question": text}, {}), text)
        self.assertTrue(chat_intent.wants_digest("带上Digest"))
        self.assertFalse(chat_intent.wants_digest("带上Digest\n不要带上摘要"))
