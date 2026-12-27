"""Exercise both chat entry points, with isolated model and transport boundaries."""
import asyncio
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from langchain_core.messages import AIMessage

from accounts.models import WeChatConnection
from kb import chat_delivery, feed_reports, wechat_ilink
from kb.models import (ChatAutomation, Document, FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed,
                       Message, OutlookThreadMessage, SharePointFile, SharePointSource, SiteConfig)
from kb.report_digest import build_facts
from kb.wechat_chat import WeChatChat
from kb.wechat_connection import seal


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False, FEED_REPORT_PUBLIC_BASE="")
class ChatDeliveryTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory()))))
        self.user = get_user_model().objects.create_user("alice")
        self.other = get_user_model().objects.create_user("bob")
        self.client.force_login(self.user)
        self.async_client.cookies = self.client.cookies
        self.kb = KnowledgeBase.objects.create(name="仓库", slug="stock", visibility="individual",
                                               category="business", created_by=self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"物料"},{"label":"库存"}])
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.user, mode="push")
        self.row = self.tracker.rows.create(status="done", values={"物料": "螺栓", "库存": 108},
                                            external_id="bolts", feed=self.feed)
        SiteConfig.objects.create(wechat_enabled=True)
        self.link = WeChatConnection(user=self.user, state="connected", linked_at=timezone.now()-timedelta(days=2),
                                     bot_id="bot", peer_id="alice@im.wechat")
        self.link.encrypted_config = seal(self.link, {"token":"fake-token", "base":wechat_ilink.DEFAULT_BASE_URL,
            "cursor":"", "bot":"bot", "peer":self.link.peer_id, "reply_at":timezone.now().timestamp(),
            "reply_context":"private-context"}, create=True)
        self.link.save()
        self.chat = WeChatChat()
        self.send = self.enterContext(patch("kb.wechat_ilink.send_text"))
        self.enterContext(patch("kb.feed_reports.post_workflow", side_effect=AssertionError))
        self.enterContext(patch("kb.agent._build_agent", side_effect=AssertionError("No RAG")))
        self.enterContext(patch("kb.teams_chat.llm_settings", return_value={"qa_enhance": True}))
        self.enterContext(patch("kb.config.llm_settings", return_value={"qa_enhance": True}))
        self.model = AsyncMock()
        self.enterContext(patch("kb.agent._get_llm", return_value=self.model))
        self.stock = {"action":"create", "kb":"stock", "report":{"title":"库存提醒",
                      "columns":["物料","库存"], "range":{"mode":"all"}, "schedule":{"cron":"0 8 * * *"}}}

    def web(self, text, command=None, thread="chat", **scope):
        async def consume():
            response = await self.async_client.post(reverse("kb:stream"), {"thread_id":thread, "message":text, **scope})
            self.assertEqual(response.status_code, 200)
            return b"".join([part async for part in response.streaming_content]).decode()
        self.model.ainvoke.return_value = AIMessage(content=json.dumps(command))
        stream = asyncio.run(consume())
        self.assertNotIn("event: error", stream)
        message = Message.objects.filter(role="ai", conversation__thread_id=thread).latest("pk")
        self.assertTrue(message.verified, stream)
        self.assertEqual(message.completion_status, "complete")
        self.assertFalse(ChatAutomation.objects.exists())
        return message.content

    def wx(self, text, command=None):
        self.model.ainvoke.return_value = AIMessage(content=json.dumps(command))
        return asyncio.run(self.chat(str(self.link.session_key), self.link.peer_id, str(uuid4()), text))

    def due(self, plan, at):
        FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=at)
        return feed_reports.run_due(at)[0]

    def test_wechat_threshold_checks_and_notifies_once_on_enter(self):
        self.stock["report"].pop("schedule")
        self.stock["report"]["trigger"] = {"condition":{"field":"库存","op":"lt","value":100}}
        reply = self.wx("当仓库库存低于 100 时通知我", self.stock)
        self.assertIn("已创建并启用", reply)
        self.assertIn("本人微信", reply)
        self.assertIn("库存 < 100", reply)
        self.assertIn("每小时", reply)
        self.assertNotIn("private-context", str(self.model.ainvoke.await_args))
        plan = FeedReportPlan.objects.get()
        self.assertEqual(plan.cron, "0 * * * *")
        self.send.assert_not_called()
        at = timezone.now() - timedelta(minutes=5)
        self.assertEqual(self.due(plan, at).status, "skipped")
        self.row.values["库存"] = 98
        self.row.save()
        delivery = self.due(plan, at + timedelta(minutes=1))
        self.assertEqual(delivery.status, "accepted", delivery.error)
        self.assertIn("螺栓", self.send.call_args.args[4])
        self.assertEqual(self.due(plan, at + timedelta(minutes=2)).status, "skipped")
        self.send.assert_called_once()

    def test_web_to_wechat_outlook_document_digest(self):
        kb = KnowledgeBase.objects.create(name="My Outlook", slug="outlook", visibility="individual",
                                          created_by=self.user, is_folder=True)
        child = KnowledgeBase.objects.create(name="inbox", slug="inbox", parent=kb,
                                             visibility="individual", created_by=self.user)
        source = SharePointSource.objects.create(kb=kb, provider="outlook")
        body = "旧邮件\n\n请联系供应商"
        doc = Document.objects.create(kb=child, original_name="mail.txt", md_content=body,
                                      file_type="txt", status="completed")
        now = timezone.now()
        SharePointFile.objects.create(source=source, current=doc, remote_id="one")
        OutlookThreadMessage.objects.create(document=doc, received=now-timedelta(days=10), key="old", start=0, length=3)
        OutlookThreadMessage.objects.create(document=doc, received=now, key="current", start=5, length=len(body)-5)
        Document.objects.filter(pk=doc.pk).update(created_at=now-timedelta(days=10))
        attachment = Document.objects.create(kb=child, original_name="quote.pdf", md_content="附件",
                                             file_type="pdf", status="completed")
        SharePointFile.objects.create(source=source, current=attachment, remote_id="attachment")
        command = {"action":"create", "kb":kb.slug, "channel":"wechat", "report":{"title":"每周邮件",
                   "columns":["待跟进"], "documents":{"fields":["待跟进"], "instructions":"提取待跟进事项"},
                   "range":{"mode":"this_week"}, "schedule":{"cron":"0 17 * * 5"},
                   "digest":{"enabled": True, "instructions":"按优先级总结"}}}
        reply = self.web("每周五下午五点，用 Digest 汇总本周 Outlook 邮件要跟进的事项，微信发给我", command)
        self.assertIn("每周五 17:00", reply)
        self.assertIn("本周", reply)
        self.assertIn("邮件收件时间", reply)
        self.assertIn("Digest", reply)
        self.assertNotIn("请联系供应商", str(self.model.ainvoke.await_args))
        plan = FeedReportPlan.objects.get()
        self.assertTrue(plan.document_based)
        self.assertFalse(plan.tracker.enabled)
        self.assertEqual(plan.spec["digest"]["language"], "zh-hans")
        self.send.assert_not_called()
        def digest(spec, headers, rows, **kwargs):
            return {"text":"联系供应商", "facts":build_facts(headers, rows, spec["digest"]),
                    "model":"fake", "generated_at":timezone.now().isoformat()}
        with patch("kb.report_documents.invoke", return_value={"rows":[{"values":{"待跟进":"联系供应商"},
                                                                       "source_line":1}]}) as extract, \
                patch("kb.report_digest.generate_digest", side_effect=digest) as generate:
            sent = self.due(plan, timezone.now())
        self.assertEqual(sent.status, "accepted", sent.error)
        extract.assert_called_once()
        self.assertEqual(extract.call_args.args[1]["document"], "[1] 请联系供应商")
        generate.assert_called_once()
        self.send.assert_called_once()
        self.assertIn("联系供应商", self.send.call_args.args[4])
        today = timezone.localdate(timezone=ZoneInfo(plan.timezone))
        self.assertEqual(feed_reports.date_window(plan.spec["range"], timezone.now(), ZoneInfo(plan.timezone)),
                         (today-timedelta(days=today.weekday()), today))

    def test_web_clarification_duplicate_pause_edit_resume_delete_across_channels(self):
        result = self.web("每天把仓库库存发给我", {"action":"ask","question":"希望每天几点发送？"})
        self.assertIn("几点", result)
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertIn("桌面收件箱", self.web("早上八点", self.stock))
        self.assertIn("每天把仓库库存发给我", self.model.ainvoke.await_args.args[0][1].content)
        self.assertIn("未重复创建", self.web("每天早上八点发送库存给我", self.stock))
        plan = FeedReportPlan.objects.get()
        key = plan.pk.hex[:8]
        self.assertIn(key, self.wx("列出我的投递任务"))
        self.assertIn("已暂停", self.wx("暂停这个任务", {"action":"pause", "id":key}))
        self.assertIn("已暂停", self.web(f"把投递 #{key} 改到九点，加上 Digest",
            {"action":"update", "id":key, "report":{"schedule":{"cron":"0 9 * * *"}, "digest":{"enabled":True}}}))
        plan.refresh_from_db()
        self.assertFalse(plan.enabled)
        self.assertIsNone(plan.next_run_at)
        self.assertTrue(plan.spec["digest"]["enabled"])
        self.assertEqual(plan.cron, "0 9 * * *")
        self.assertIn("已启用", self.web("恢复它", {"action":"resume", "id":key}))
        plan.refresh_from_db()
        self.assertIsNotNone(plan.next_run_at)
        self.assertIn("确认删除", self.web("删除这条投递", {"action":"delete", "id":key}))
        self.assertTrue(FeedReportPlan.objects.exists())
        self.assertIn("已取消", self.web("取消"))
        self.assertTrue(FeedReportPlan.objects.exists())
        self.assertIn("确认删除", self.wx("删除这条投递", {"action":"delete", "id":key}))
        self.assertIn("已删除", self.wx("确认删除"))
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertTrue(self.tracker.rows.exists())
        self.assertTrue(KnowledgeFeed.objects.filter(pk=self.feed.pk).exists())

    def test_hidden_fields_foreign_kb_and_scoped_ownership(self):
        self.kb.active_fields = ["物料"]
        self.kb.save()
        other = KnowledgeBase.objects.create(name="不可见", slug="private", visibility="individual", created_by=self.other)
        self.web("每天 8 点投递仓库清单", {**self.stock,"kb":other.slug})
        catalog = json.loads(self.model.ainvoke.await_args.args[0][1].content)
        self.assertNotIn("不可见", str(catalog))
        self.assertNotIn("库存", str(catalog["sources"]))
        self.assertIn("未知字段", self.web("每天 8 点投递仓库库存", self.stock))
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertFalse(KbTracker.objects.filter(kb=other).exists())
        self.assertIn("当前记录", self.web("每天 8 点投递库存", self.stock, thread="row",
                                       scope_kb=self.kb.slug, scope_row=self.row.pk))

    def test_recheck_revision_and_wechat_binding(self):
        self.web("每天 8 点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        self.web("删除库存提醒", {"action":"delete","id":plan.pk.hex[:8]})
        plan.save()
        self.assertIn("已变化", self.web("确认删除"))
        self.assertTrue(FeedReportPlan.objects.exists())
        async def unlink(*args):
            await WeChatConnection.objects.filter(pk=self.link.pk).aupdate(session_key=uuid4())
            return AIMessage(content=json.dumps({"action":"pause","id":plan.pk.hex[:8]}))
        self.model.ainvoke.side_effect = unlink
        self.wx("暂停库存提醒")
        plan.refresh_from_db()
        self.assertTrue(plan.enabled)

    def test_no_side_effects_for_unrelated_qa_and_untrusted_destinations(self):
        for text in ("每天的库存是多少？", "如何设置定时投递？", "每天从官网采集时间，变化就提醒我", "总结本周邮件",
                     "汇总每个项目的库存", "先不要创建每天发库存的投递计划", "不用提醒我每天检查仓库",
                     "新建 scheduled/conditioned delivery 带 digest，能不能在普通的 chat 窗口完成啊",
                     "用微信", "翻译这句：库存不足就告诉我", "Don't send me daily inventory reports"):
            self.assertIsNone(chat_delivery.request_context({"llm":{}, "question":text,"memory_input":text,
                "user_id":self.user.pk, "conversation_id":"web", "user_message_id":2}, []))
        self.web("每天八点发库存给我", {**self.stock,"channel":"email","recipient":"other@example.test"})
        self.assertFalse(FeedReportPlan.objects.exists())
        self.link.delete()
        self.assertIn("连接", self.web("每天八点微信发给我库存", {**self.stock,"channel":"wechat"}))
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_conversational_schedule_digest_and_channel_followups_keep_one_task(self):
        question = "我想每天早上八点收到一份仓库库存简报"
        self.assertIn("渠道", self.web(question, {"action":"ask", "question":"你想用哪个渠道？"}))
        # The follow-up specifies delivery settings even if the model omits them.
        created = self.web("用微信，带上摘要", self.stock)
        self.assertIn("本人微信", created)
        self.assertIn("Digest", created)
        self.assertIn(question, self.model.ainvoke.await_args.args[0][1].content)
        before = FeedReportPlan.objects.get()
        self.assertIn("桌面收件箱", self.web("via desktop instead", {"action":"update", "channel":"desktop"}))
        self.assertIn("本人微信", self.web("用微信发吧", {"action":"update"}))
        updated = FeedReportPlan.objects.get()
        self.assertEqual(updated.pk, before.pk)
        self.assertEqual(updated.spec["digest"], before.spec["digest"])
        self.assertEqual(updated.cron, "0 8 * * *")
        self.web("不要带上Digest", {"action":"update", "id":updated.pk.hex[:8], "report":{"digest":{"enabled":True}}})
        updated.refresh_from_db()
        self.assertFalse(updated.spec["digest"]["enabled"])
        self.send.assert_not_called()

    def test_classified_delivery_for_an_existing_collector_still_needs_a_typed_command(self):
        def request(text):
            return chat_delivery.request_context({"llm":{}, "question":text,"memory_input":text,
                "user_id":self.user.pk, "conversation_id":"web", "user_message_id":2, "classified_delivery":True}, [])
        self.assertIsNotNone(request("每天 8 点把自动采集库的库存发给我"))
        self.assertIsNone(request("自动采集库的当前库存是多少"))
        self.assertIsNone(request("怎么新建从自动采集库每天推送的任务？"))
        self.model.ainvoke.side_effect = [AIMessage(content='{"action":"delivery"}'),
                                          AIMessage(content=json.dumps(self.stock))]
        self.assertIn("已创建并启用投递任务", self.web("每天 8 点把自动采集库的库存发给我"))
        self.assertEqual(FeedReportPlan.objects.get().tracker, self.tracker)

    def test_spoken_threshold_condition_must_not_turn_into_unconditional_delivery(self):
        for index, phrase in enumerate(("仓库库存少于十件就跟我说一声", "仓库库存 < 10 时发微信",
                                        "Let me know if warehouse stock falls below ten",
                                        "Create a conditioned delivery for low warehouse stock")):
            with self.subTest(phrase=phrase):
                self.assertIn("触发条件", self.web(phrase, self.stock, thread=f"threshold-{index}"))
        self.assertFalse(FeedReportPlan.objects.exists())
        self.stock["report"].pop("schedule")
        self.stock["report"]["trigger"] = {"condition":{"field":"库存", "op":"lt", "value":10}}
        self.stock["report"]["digest"] = {"enabled":True, "language":"en"}
        reply = self.web("Ping me when warehouse stock falls below 10, with a digest", self.stock)
        self.assertIn("库存 < 10", reply)
        self.assertIn("Digest", reply)
        self.assertIn("每小时", reply)

    def test_do_not_guess_channel_or_followup_task_and_allow_abandoning_unfinished_request(self):
        self.assertIn("渠道", self.web("每天八点给我一份库存清单，不要用微信", {**self.stock, "channel":"wechat"}, thread="no-wx"))
        self.assertIn("渠道", self.web("每天八点给我一份库存清单", {**self.stock, "channel":"wechat"}))
        self.model.ainvoke.reset_mock()
        self.assertIn("取消", self.web("算了", self.stock))
        self.model.ainvoke.assert_not_awaited()
        self.assertFalse(FeedReportPlan.objects.exists())
        self.web("每天八点给我一份库存清单", self.stock)
        plan = FeedReportPlan.objects.get()
        other = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, enabled=True, spec=plan.spec)
        command = {"action":"update", "id":other.pk.hex[:8], "channel":"wechat"}
        self.assertIn("编号", self.web("用微信", command))
        other.refresh_from_db()
        self.assertEqual(other.spec["delivery"], {"kind":"desktop"})
        self.send.assert_not_called()

    def test_exact_commands_need_no_model_and_cannot_cross_accounts(self):
        self.web("每天早上八点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        key = plan.pk.hex[:8]
        other = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.other, enabled=True,
                                              spec={**plan.spec, "title":"别人的任务"})
        self.model.ainvoke.reset_mock()
        self.assertNotIn("别人的任务", self.web("我的投递任务"))
        self.assertIn("请指定", self.wx("暂停 #" + other.pk.hex[:8]))
        other.refresh_from_db()
        self.assertTrue(other.enabled)
        self.assertIn("已暂停", self.wx("暂停 #" + key))
        self.assertIn("已启用", self.web("恢复投递任务 #" + key))
        self.assertIn("确认删除", self.web("删除 #" + key))
        self.assertIn("已删除", self.web("确认删除"))
        self.model.ainvoke.assert_not_awaited()

    def test_read_only_replay_uses_current_scope_without_sending_or_claiming(self):
        self.stock["report"]["trigger"] = {"condition": {"field": "库存", "op": "lt", "value": 120},
                                            "notify": "on_enter"}
        self.web("每天八点库存低于120才提醒我", self.stock)
        plan = FeedReportPlan.objects.get()
        key = plan.pk.hex[:8]
        self.model.ainvoke.reset_mock()
        with patch("kb.feed_reports.table", wraps=feed_reports.table) as read:
            result = self.wx(f"回放投递 #{key}")
        self.assertIn("预计投递 1 次", result)
        self.assertIn("检查 7 次", result)
        self.assertIn("螺栓", result)
        self.assertIn("下次检查", result)
        self.assertEqual(read.call_count, 1)
        self.assertIn("预计投递 1 次", self.web(f"replay #{key}"))
        self.model.ainvoke.assert_not_awaited()
        self.send.assert_not_called()
        self.assertFalse(plan.deliveries.exists())
        plan.refresh_from_db()
        self.assertFalse(plan.trigger_state)
        self.assertIn("预计投递 1 次", self.web(f"帮我试算一下投递 #{key} 每天的结果",
                                                   {"action":"update","id":key,"report":{"trigger":None}}))
        plan.refresh_from_db()
        self.assertIn("trigger", plan.spec)
        self.kb.active_fields = ["库存"]
        self.kb.save(update_fields=["active_fields"])
        self.assertNotIn("螺栓", self.web(f"回放 #{key}"))

    def test_replay_documents_does_not_rerun_inference(self):
        self.web("每天八点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        with patch("kb.feed_reports.table", side_effect=AssertionError("no inference")):
            plan.spec["documents"] = {"fields": ["物料", "库存"], "instructions": "筛选"}
            plan.save()
            self.assertIn("只显示实际记录", self.web(f"回放 #{plan.pk.hex[:8]}"))
        self.assertFalse(plan.deliveries.exists())

    def test_incomplete_condition_does_not_enable_unconditional_sends(self):
        self.assertIn("触发条件", self.wx("每天8点库存低于100时通知我", self.stock))
        self.assertFalse(FeedReportPlan.objects.exists())
        self.stock["report"]["trigger"] = {"condition":{"digest":"供应商有交付风险"}}
        self.stock["report"]["digest"] = {"enabled":True, "instructions":"说明风险"}
        self.assertIn("Digest 判断", self.wx("每天8点如果有交付风险就通知我，带上Digest", self.stock))
        plan = FeedReportPlan.objects.get()
        self.assertEqual(plan.spec["trigger"]["condition"]["digest"], "供应商有交付风险")
        self.assertIn("已更新", self.web(f"把投递 #{plan.pk.hex[:8]} 改成下午三点",
            {"action":"update","id":plan.pk.hex[:8],"report":{"schedule":{"cron":"0 15 * * *"}}}))
        before = plan.spec
        plan.refresh_from_db()
        self.assertEqual(plan.spec["trigger"], before["trigger"])
        self.assertEqual(plan.spec["digest"], before["digest"])
        self.assertEqual(plan.spec["delivery"], before["delivery"])
        self.assertEqual(plan.cron, "0 15 * * *")

    @override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
    def test_external_channels_use_the_owners_profile_and_only_typed_recipient(self):
        workflow = "https://fixture.logic.azure.com/workflows/test/triggers/manual/paths/invoke?sig=fixture"
        self.client.post(reverse("accounts:teams_workflows"),
                         {"email_workflow_url":workflow, "chat_workflow_url":workflow})
        command = {**self.stock, "channel":"email"}
        reply = self.web("每天早上八点把库存发送到 user@example.com", command)
        self.assertIn("已创建", reply)
        plan = FeedReportPlan.objects.get()
        self.assertEqual(plan.spec["delivery"], {"kind":"email","recipient":"user@example.com"})
        self.assertNotIn(workflow, plan.destination)
        key = plan.pk.hex[:8]
        self.assertIn("Teams", self.wx(f"把 #{key} 改成发到 Teams 私聊",
                                        {"action":"update","id":key,"channel":"teams"}))
        plan.refresh_from_db()
        self.assertEqual(plan.spec["delivery"], {"kind":"teams"})
        self.assertEqual(feed_reports.destination(plan)["workflows"]["teams"], workflow)
        self.assertNotIn(workflow, str(self.model.ainvoke.await_args_list))

    def test_clarification_binds_explicit_task_and_revision(self):
        self.web("每天八点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        other = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, spec=plan.spec)
        ask = {"action":"ask", "question":"改到几点？"}
        change = {"action":"update", "id":other.pk.hex[:8], "report":{"schedule":{"cron":"0 9 * * *"}}}
        self.web(f"修改投递 #{plan.pk.hex[:8]} 的时间", ask)
        self.assertIn("已更新", self.web("早上九点", change))
        plan.refresh_from_db()
        self.assertEqual(plan.cron, "0 9 * * *")
        self.assertNotEqual(FeedReportPlan.objects.get(pk=other.pk).cron, plan.cron)
        self.web(f"修改投递 #{plan.pk.hex[:8]} 的时间", ask)
        plan.save()
        self.assertIn("已变化", self.web("早上九点", change))

    def test_switch_target_resets_previous_ask_and_validation_errors_keep_revision(self):
        self.web("每天八点发送库存", self.stock)
        first = FeedReportPlan.objects.get()
        other = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, spec=first.spec)
        a, b = first.pk.hex[:8], other.pk.hex[:8]
        ask = {"action":"ask", "question":"改到几点？"}
        change = {"action":"update", "id":a, "report":{"schedule":{"cron":"0 9 * * *"}}}
        self.web(f"修改投递 #{a} 的时间", ask)
        self.web(f"修改投递 #{b} 的时间", ask)
        self.assertIn("已更新", self.web("早上九点", change))
        first.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(first.cron, "0 8 * * *")
        self.assertEqual(other.cron, "0 9 * * *")
        failed = self.web(f"修改投递 #{a} 的时间", {**change, "report":{"schedule":{}}})
        self.assertIn(f"投递 #{a} · ", failed)
        first.save()
        self.assertIn("已变化", self.web("早上九点", change))
        first.refresh_from_db()
        self.assertEqual(first.cron, "0 8 * * *")

    def test_schedule_change_preserves_condition_even_if_model_includes_null(self):
        self.stock["report"]["trigger"] = {"condition":{"field":"库存","op":"lt","value":10}}
        self.web("每天八点库存低于10才提醒我", self.stock)
        plan = FeedReportPlan.objects.get()
        key = plan.pk.hex[:8]
        original = plan.spec["trigger"]
        update = {"action":"update", "id":key, "report":{"trigger":None, "schedule":{"cron":"0 9 * * *"}}}
        self.assertIn("已更新", self.web(f"把条件投递 #{key} 的时间改到早上九点", update))
        plan.refresh_from_db()
        self.assertEqual(plan.cron, "0 9 * * *")
        self.assertEqual(plan.spec.get("trigger"), original)
        self.assertIn("已更新", self.web(f"修改投递 #{key}，取消触发条件", {
            "action":"update","id":key,"report":{"trigger":None}}))
        plan.refresh_from_db()
        self.assertNotIn("trigger", plan.spec)

    def test_missing_condition_update_repaired_before_applying(self):
        self.web("每天八点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        partial = {"action":"update","id":plan.pk.hex[:8],"report":{"digest":{"enabled":True}}}
        text = f"修改投递 #{plan.pk.hex[:8]}，只有库存低于 10 才提醒我并附上摘要"
        self.assertIn("触发条件", self.web(text, partial))
        plan.refresh_from_db()
        self.assertFalse(plan.spec.get("digest",{}).get("enabled"))
        trigger = {"condition":{"field":"库存","op":"lt","value":10}}
        self.model.ainvoke.side_effect = [AIMessage(content=json.dumps(cmd)) for cmd in
            (partial, {"action":"update","report":{"trigger":trigger}})]
        self.assertIn("已更新", self.web(text, thread="repair"))
        plan.refresh_from_db()
        self.assertEqual(plan.spec["trigger"]["condition"], trigger["condition"])
        self.assertTrue(plan.spec["digest"]["enabled"])

    @override_settings(ALLOWED_HOSTS=["kb.example.test","testserver"], FEED_REPORT_PUBLIC_BASE="")
    def test_distinct_teams_destinations_use_validated_web_origin(self):
        workflow = "https://fixture.logic.azure.com/workflows/test/triggers/manual/paths/invoke?sig=fixture"
        self.client.post(reverse("accounts:teams_workflows"),
                         {"chat_workflow_url":workflow+"1","channel_workflow_url":workflow+"2"})
        command = {**self.stock, "channel":"teams"}
        with patch("django.http.HttpRequest.get_host", return_value="kb.example.test"):
            for index, dest in enumerate(("私聊", "频道")):
                self.assertIn("已创建", self.web(f"每天八点发送库存到 Teams {dest}", command, thread=f"dest-{index}"))
            self.assertIn("未重复", self.web("每天八点发送库存到 Teams 频道", command, thread="retry"))
        self.assertEqual(FeedReportPlan.objects.count(), 2)
        for plan in FeedReportPlan.objects.all():
            self.assertEqual(feed_reports.site_address(feed_reports.destination(plan))["public_base"],
                             "http://kb.example.test")

    def test_stale_plan_cannot_be_overwritten_during_planning(self):
        self.web("每天早上八点发送库存", self.stock)
        plan = FeedReportPlan.objects.get()
        async def concurrent_edit(*args):
            await FeedReportPlan.objects.filter(pk=plan.pk).aupdate(updated_at=timezone.now(), enabled=False)
            return AIMessage(content=json.dumps({"action":"update", "id":plan.pk.hex[:8],
                                                  "report":{"schedule":{"cron":"0 7 * * *"}}}))
        self.model.ainvoke.side_effect = concurrent_edit
        self.assertIn("已变化", self.web("把库存提醒改成早上七点"))
        plan.refresh_from_db()
        self.assertFalse(plan.enabled)
        self.assertEqual(plan.cron, "0 8 * * *")
