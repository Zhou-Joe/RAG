import asyncio
import uuid
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from langchain_core.messages import AIMessage
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import (ChatAutomation, ConnectorDraft, Conversation, FeedReportPlan, KbTracker,
                       KnowledgeBase, KnowledgeFeed, Message)
from kb.tests.test_conversation_context import ConversationModel, call


class ChatHandoffTests(TransactionTestCase):
    def test_agent_only_proposes_and_replays_card_until_user_starts_builder(self):
        owner = get_user_model().objects.create_user("task-chat")
        self.client.force_login(owner)
        self.async_client.cookies = self.client.cookies
        model = ConversationModel(responses=[
            call("propose_automation", {"kind": "collect_deliver"}, "plan"),
            AIMessage(content="请核对采集和投递需求。"),
        ])

        async def consume():
            response = await self.async_client.post(reverse("kb:stream"), {
                "thread_id": "daily", "message": "每天从官网采集时间，变化就提醒我"})
            return b"".join([part async for part in response.streaming_content]).decode()

        with patch("kb.config.llm_settings", return_value={"qa_enhance": False}), \
             patch("kb.agent._get_llm", return_value=model):
            stream = asyncio.run(consume())
        self.assertIn("event: automation", stream)
        self.assertIn("collect_deliver", stream)
        self.assertFalse(ConnectorDraft.objects.exists())
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertFalse(KnowledgeFeed.objects.exists())
        url = reverse("kb:conv_messages", args=["daily"])
        card = self.client.get(url).json()["messages"][-1]["automation"]
        self.assertEqual(card["kind"], "collect_deliver")
        self.assertFalse(card["draft"])
        data = {"prompt": "试采每日开放时间", "via_chat": True, "chat_answer": card["answer"]}
        with patch("kb.collector_api.start_async") as run:
            created = self.client.post(reverse("kb:connector_create"), data, content_type="application/json")
            self.assertEqual(created.status_code, 202)
            run.assert_called_once()
            self.assertEqual(self.client.post(reverse("kb:connector_create"), data,
                                              content_type="application/json").status_code, 400)
            run.assert_called_once()
        job = ConnectorDraft.objects.get()
        self.assertTrue(job.retain_context)
        self.assertEqual(job.created_via, "chat")
        self.assertEqual(self.client.get(url).json()["messages"][-1]["automation"]["draft"], str(job.pk))
        self.client.post(reverse("kb:connector_forget"), {"ids": [str(job.pk)]}, content_type="application/json")
        self.assertTrue(ConnectorDraft.objects.filter(pk=job.pk).exists())


class TaskAccessTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("sender")
        self.other = get_user_model().objects.create_user("other", is_staff=True)
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="合同", slug="contracts", visibility="individual", created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "到期日"}])

    def test_digest_in_chat_always_starts_fresh_and_respects_permissions(self):
        existing = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.owner)
        page = self.client.get(reverse("kb:digest_start"), {"embed": "1", "kb": self.kb.slug}, follow=True)
        self.assertEqual(page["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotContains(page, 'id="ragAssistant"')
        self.assertNotEqual(page.context["tracker_plan_id"], existing.pk)
        self.assertContains(page, "automation-embedded")
        self.assertEqual(FeedReportPlan.objects.count(), 1)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("kb:tracker_delivery", args=[self.kb.slug]),
                                         {"embed": 1}).status_code, 404)

    def test_cannot_bind_another_users_message_or_draft(self):
        conv = Conversation.objects.create(user=self.other, thread_id="other-user")
        msg = Message.objects.create(conversation=conv, role="ai", content="123")
        ChatAutomation.objects.create(answer=msg, kind="delivery")
        job = ConnectorDraft.objects.create(user=self.other, prompt="private content", retain_context=True, created_via="chat")
        self.assertEqual(self.client.get(reverse("kb:connector_builder"), {"embed": 1, "draft": job.pk}).status_code, 404)
        self.assertEqual(self.client.get(reverse("kb:chat_automations")).json()["items"], [])
        target = reverse("kb:tracker_delivery_action", args=[self.kb.slug, uuid.uuid4()])
        with patch("kb.collector_api.start_async") as run:
            response = self.client.post(target, {"via_chat": True, "chat_answer": msg.pk, "prompt": "汇总合同"},
                                        content_type="application/json")
            self.assertEqual(response.status_code, 404)
            run.assert_not_called()
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_cross_library_design_reopens_from_its_own_chat_message(self):
        from kb.tests.test_digest_design import answer, proposal
        other = KnowledgeBase.objects.create(name="支出", slug="cost", visibility="individual", created_by=self.owner)
        thread = Conversation.objects.create(user=self.owner, thread_id="design-card")
        msg = Message.objects.create(conversation=thread, role="ai", content="请核对分析要求")
        ChatAutomation.objects.create(answer=msg, kind="cross")
        token = uuid.uuid4()
        with patch("kb.digest_design.infer_digest", return_value=answer(proposal())):
            response = self.client.post(reverse("kb:digest_design_new") + "?embed=1", {
                "action": "talk", "token": token, "revision": 0, "libraries": [self.kb.pk, other.pk],
                "chat_answer": msg.pk, "message": "按项目分别计算",
            })
        url = reverse("kb:digest_design_draft", args=[token])
        self.assertRedirects(response, url + "?embed=1")
        card = self.client.get(reverse("kb:conv_messages", args=[thread.thread_id])).json()["messages"][-1]["automation"]
        self.assertEqual(card["draft"], str(token))
        self.assertEqual(self.client.get(reverse("kb:chat_automations")).json()["items"][0]["url"], url)
        self.assertFalse(FeedReportPlan.objects.exists())
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("kb:chat_automations")).json()["items"], [])

    def test_cleared_context_no_longer_appears_in_recent_or_resumes(self):
        job = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, created_via="chat",
                                            retain_context=True, status="context_cleared")
        self.assertEqual(self.client.get(reverse("kb:chat_automations")).json()["items"], [])
        self.assertEqual(self.client.get(reverse("kb:connector_builder"), {"draft": job.pk}).status_code, 404)
        self.assertEqual(self.client.get(reverse("kb:connector_thread", args=[job.pk])).status_code, 404)

    def test_recent_list_has_latest_revision_only_and_does_not_expose_contents(self):
        job = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, prompt="private text",
                                            created_via="chat", retain_context=True, status="revised")
        child = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, prompt="private text", parent=job,
                                              created_via="chat", retain_context=True, status="ready")
        response = self.client.get(reverse("kb:chat_automations"))
        self.assertEqual(len(response.json()["items"]), 1)
        self.assertContains(response, str(child.pk))
        self.assertNotContains(response, "private text")
        self.kb.created_by = self.other
        self.kb.save(update_fields=["created_by"])
        self.assertEqual(self.client.get(reverse("kb:chat_automations")).json()["items"], [])


class TaskBrowserTests(StaticLiveServerTestCase):
    def test_history_card_prefills_then_reopens_the_same_preview_after_reload(self):
        owner = get_user_model().objects.create_user("chat-reopen")
        self.client.force_login(owner)
        thread = Conversation.objects.create(user=owner, thread_id="chat-reopen", title="采集")
        request = "每天从示例站点采集开放时间"
        Message.objects.create(conversation=thread, role="user", content=request)
        msg = Message.objects.create(conversation=thread, role="ai", content="请确认要求")
        ChatAutomation.objects.create(answer=msg, kind="collect")
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as pw, patch("kb.collector_api.start_async") as start:
            browser = pw.chromium.launch(**launch_options())
            try:
                page = browser.new_page()
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page.goto(self.live_server_url + reverse("kb:ask") + "?conv=chat-reopen")
                chat = page.frame_locator("#ragChatFrame")
                card = chat.locator(".chat-task-card button")
                task = chat.frame_locator("#chatTaskFrame iframe")
                card.click(timeout=6000)
                expect(task.locator("#connectorPrompt")).to_have_value(request)
                start.assert_not_called()
                task.locator("#connectorSend").click()
                expect(task.locator(".cx-turn")).to_be_visible()
                chat.locator("#chatTaskBack").click()
                expect(card).to_have_text("继续任务")
                page.reload()
                expect(card).to_have_text("继续任务")
                card.click()
                expect(task.locator(".cx-turn")).to_contain_text(request)
                start.assert_called_once()
            finally:
                browser.close()

    def test_mobile_chat_has_its_own_draft_and_task_composer(self):
        owner = get_user_model().objects.create_user("chat-mobile")
        kb = KnowledgeBase.objects.create(name="每日合同", slug="daily-log", visibility="individual", created_by=owner)
        KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "合同号"}])
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as pw, patch("kb.collector_api.start_async"):
            browser = pw.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width":390, "height":844}, reduced_motion="reduce")
                context.add_cookies([{"name":settings.SESSION_COOKIE_NAME, "value":cookie, "url":self.live_server_url}])
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(self.live_server_url + reverse("kb:ask") + "?scope_kb=daily-log")
                chat = page.frame_locator("#ragChatFrame")
                chat.locator("#input").fill("未发送的知识问题")
                expect(chat.locator(".composer #chatTasks, .qa-head #chatDigestLink")).to_have_count(0)
                self.assertTrue(chat.locator(".qa-head #chatTasks").evaluate(
                    "b => b.scrollWidth <= b.clientWidth && b.querySelector('span').getClientRects().length === 1"))
                self.assertGreater(chat.locator("#input").bounding_box()["width"], 150)
                chat.locator("#chatTasks").click()
                chat.locator('[data-kind="collect_deliver"]').click()
                task = chat.frame_locator("#chatTaskFrame iframe")
                task.locator("#connectorPrompt").fill("每天采集运营时间，有变化请提醒我")
                task.locator("#connectorSend").click()
                expect(task.locator(".cx-turn")).to_be_visible()
                chat.locator("#chatTaskBack").click()
                expect(chat.locator("#input")).to_have_value("未发送的知识问题")
                chat.locator("#chatTasks").click()
                chat.locator('[data-kind="collect_deliver"]').click()
                expect(task.locator("#connectorPrompt")).to_be_editable()
                expect(task.locator(".cx-turn")).to_have_count(0)
                chat.locator("#chatTaskBack").click()
                chat.locator("#chatTasks").click()
                chat.locator("#chatDigestLink").click()
                expect(task.locator("#connectorPage[data-tracker-plan]")).to_be_visible()
                expect(task.locator('#reportMode [value="digest"]')).to_be_checked()
                expect(task.locator("#connectorPrompt")).to_be_editable()
                chat.locator("#chatTaskBack").click()
                chat.locator("#chatTasks").click()
                expect(chat.locator("#chatRecentTasks button").first).to_contain_text("采集并投递")
                chat.locator("#chatRecentTasks button").first.click()
                expect(task.locator(".cx-turn")).to_contain_text("每天采集运营时间")
                self.assertEqual(len(context.pages), 1)
                self.assertFalse(errors, errors)
            finally:
                browser.close()
        self.assertFalse(KnowledgeFeed.objects.exists())
        self.assertFalse(FeedReportPlan.objects.exists())
