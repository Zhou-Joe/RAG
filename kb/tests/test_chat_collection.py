"""Web chat can ask the collector for previews. No model output counts as user input."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import chat_collection as chat
from kb.models import (ChatAutomation, ConnectorDraft, Conversation, FeedReportPlan, KnowledgeBase,
                       KnowledgeFeed, Message, PersonalMCPConnection)


class ChatCollectionTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user("collector")
        self.other = get_user_model().objects.create_user("outsider")
        self.thread = Conversation.objects.create(user=self.owner, thread_id="regular")
        self.start = self.enterContext(patch("kb.collector_api.start_async"))
        self.enterContext(patch("kb.collector_api.approve", side_effect=AssertionError("preview only")))
        self.kb = KnowledgeBase.objects.create(name="维修台账", slug="repairs", is_folder=True,
                                               created_by=self.owner, visibility="individual")

    def ask(self, text):
        turn = Message.objects.create(conversation=self.thread, role="user", content=text)
        self.answer = Message.objects.create(conversation=self.thread, role="ai", content="", completion_status="running")
        return {"user_id": self.owner.pk, "conversation_id": str(self.thread.pk), "llm": {},
                "allowed_kb_slugs": [self.kb.slug], "user_message_id": turn.pk, "answer_id": self.answer.pk}

    def finish(self, job=None, status="ready"):
        self.answer.completion_status = "complete"
        self.answer.save(update_fields=["completion_status"])
        if job:
            job.status = status
            job.save(update_fields=["status"])
        return ChatAutomation.objects.create(answer=self.answer, draft=job, kind="collect", inline=True)

    def test_multiturn_preview_uses_only_the_original_messages_and_runs_after_commit(self):
        first = "每天定时采集报价，超过 500 时发微信摘要"
        self.ask(first)
        self.finish()
        url = "https://prices.example.test/items?type=tool"
        cfg = self.ask(url)
        with self.captureOnCommitCallbacks(execute=True):
            job = chat.prepare(cfg, text=first + "\n" + url, deliver=True, digest=True)
            self.start.assert_not_called()
        self.start.assert_called_once_with(job.pk)
        self.assertEqual(job.prompt, first + "\n" + url)
        self.assertEqual(job.api_url, url)
        self.assertTrue(job.collect_then_deliver)
        self.assertFalse(job.digest_requested or job.report_only)
        self.assertEqual(job.created_via, "chat")
        self.assertTrue(job.retain_context)
        self.assertIsNone(job.kb_id)
        self.assertFalse(KnowledgeFeed.objects.exists() or FeedReportPlan.objects.exists())

    def test_raw_request_scope_and_current_identity_are_required(self):
        text = "自动采集 https://prices.example.test/items"
        cfg = self.ask(text)
        for extra in ({"user_id": self.other.pk}, {"answer_id": 0}, {"attachment_ids": ["test"]},
                      {"llm": {"wechat_chat": True}}, {"search_scope": {"row": 3}}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                chat.prepare({**cfg, **extra}, text=text)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text.replace("prices", "model-generated"))
        self.finish()
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text)
        self.assertFalse(ConnectorDraft.objects.exists())

    def test_never_reuses_sources_from_unrelated_qa(self):
        url = "https://prices.example.test"
        self.ask(url)
        self.answer.completion_status = "complete"
        self.answer.save()
        text = "每天采集价格"
        cfg = self.ask(text)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=url + "\n" + text)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text)

    def test_explicit_target_requires_user_mention_and_writable_scope(self):
        text = "每日采集 https://repairs.example.test/repairs"
        with self.assertRaises(ValueError):
            chat.prepare(self.ask(text), text=text, kb_slug="repairs")
        self.finish()
        text = text + " 写入维修台账"
        cfg = self.ask(text)
        with self.assertRaises(ValueError):
            chat.prepare({**cfg, "allowed_kb_slugs": []}, text=text, kb_slug="repairs")
        job = chat.prepare(cfg, text=text, kb_slug="repairs")
        self.assertEqual(job.kb, self.kb)
        self.finish(job)
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(created_by=self.other)
        change = "改成工作日"
        with self.assertRaises(ValueError):
            chat.prepare(self.ask(change), text=change, previous_id=job.pk)
        self.assertEqual(ConnectorDraft.objects.get().status, "ready")

    def test_source_url_and_follow_up_delivery_can_change_before_approval(self):
        text = "每天采集 https://local.example.test/api"
        job = chat.prepare(self.ask(text), text=text)
        self.finish(job, "needs_info")
        change = "地址改成 https://new.example.test/v2，另外每天发摘要给我"
        child = chat.prepare(self.ask(change), text=change, previous_id=str(job.pk), deliver=True, digest=True)
        self.assertEqual(child.api_url, "https://new.example.test/v2")
        self.assertEqual(child.feedback, change)
        self.assertEqual(child.parent, job)
        self.assertTrue(child.collect_then_deliver)
        self.assertFalse(child.report_only or child.digest_requested)
        self.finish(child)
        again = "每小时取一次"
        leaf = chat.prepare(self.ask(again), text=again, previous_id=child.pk)
        self.assertTrue(leaf.collect_then_deliver)
        self.assertEqual(leaf.api_url, child.api_url)

    def test_existing_feed_receives_report_revisions_without_another_collection(self):
        feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.owner)
        text = "采集维修记录 https://api.example.test"
        self.ask(text)
        job = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, feed=feed, created_via="chat",
                                            retain_context=True, prompt=text, collect_then_deliver=True)
        self.finish(job, "enabled")
        for request, options, report, digest in [
            ("超过五次才推送", {"deliver": True}, True, False),
            ("增加 Digest", {"deliver": True, "digest": True}, True, True),
            ("改到每天八点", {}, True, True),
            ("采集接口改为 https://new.example.test", {"deliver": False}, False, False),
        ]:
            job = chat.prepare(self.ask(request), text=request, previous_id=job.pk, **options)
            job.refresh_from_db()
            self.assertEqual(job.report_only, report)
            self.assertEqual(job.digest_requested, digest)
            self.assertFalse(job.collect_then_deliver)
            self.finish(job)
        self.assertEqual(KnowledgeFeed.objects.count(), 1)
        self.assertFalse(FeedReportPlan.objects.exists())

    def test_only_latest_owned_draft_in_current_chat_can_be_revised(self):
        first = "每天采集 https://first.example.test"
        job = chat.prepare(self.ask(first), text=first)
        self.finish(job)
        second = "每天采集 https://second.example.test"
        newer = chat.prepare(self.ask(second), text=second)
        card = self.finish(newer)
        text = "改成早上 8 点"
        cfg = self.ask(text)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text, previous_id=job.pk)
        card.inline = False
        card.save()
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text, previous_id=newer.pk)
        card.inline = True
        card.save()
        ConnectorDraft.objects.create(user=self.owner, parent=newer, status="ready")
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text, previous_id=newer.pk)
        newer.revisions.all().delete()
        ConnectorDraft.objects.filter(pk=newer.pk).update(user=self.other)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=text, previous_id=newer.pk)

    def test_mcp_name_must_match_one_of_the_users_own_explicit_connections(self):
        link = PersonalMCPConnection.objects.create(user=self.owner, name="Meetings", url="https://meeting.example.test")
        PersonalMCPConnection.objects.create(user=self.other, name="Secret", url="https://private.example.test")
        self.assertEqual(chat.mcp_names(self.owner.pk), ["Meetings"])
        request = "每天从 Meetings 拉取纪要"
        cfg = self.ask(request)
        with self.assertRaises(ValueError):
            chat.prepare(cfg, text=request, mcp_name="Secret")
        job = chat.prepare(cfg, text=request, mcp_name="meetings")
        self.assertEqual(job.mcp_connection_id, link.pk)
        self.assertNotIn(link.url, job.prompt)
        self.finish(job)
        link.delete()
        text = "改成每周"
        with self.assertRaises(ValueError):
            chat.prepare(self.ask(text), text=text, previous_id=job.pk)

    def test_secret_sources_are_kept_out_of_preview_and_planner(self):
        for item in ("https://a:b@example.test", "Bearer sample", "密码：sample",
                     "Authorization: Basic sample", "https://example.test?api-key=sample",
                     "HTTPS://example.test?sig=sample", "https://ab.logic.azure.com/path"):
            self.assertTrue(chat.contains_secrets(item), item)
        self.assertFalse(chat.contains_secrets("每天读取 https://example.test?type=tools，可能需要登录"))
        text = "定时采集 https://api.example.test?token=sample"
        with self.assertRaises(ValueError):
            chat.prepare(self.ask(text), text=text)
        self.assertFalse(ConnectorDraft.objects.exists())

    def revise(self, job, **changes):
        return self.client.post(reverse("kb:connector_refine", args=[job.pk]),
                                {"feedback": "补充库存数量", "via_chat": True, **changes},
                                content_type="application/json")

    def test_embedded_revision_preserves_same_card_and_chat_can_continue(self):
        self.client.force_login(self.owner)
        text = "每天自动采集 https://example.test/inventory 并投递报表"
        job = chat.prepare(self.ask(text), text=text, deliver=True)
        card = self.finish(job, "needs_info")
        ConnectorDraft.objects.filter(pk=job.pk).update(allow_private=False)
        response = self.revise(job)
        self.assertEqual(response.status_code, 202)
        child = job.revisions.get()
        card.refresh_from_db()
        self.assertEqual(card.draft, child)
        self.assertFalse(child.allow_private)
        self.assertEqual(card.kind, "collect_deliver")
        self.assertTrue(response.json()["job"]["collect_then_deliver"])
        self.assertFalse(response.json()["job"]["report_only"])
        child.status = "ready"
        child.save(update_fields=["status"])
        change = "频率改为每周"
        leaf = chat.prepare(self.ask(change), text=change, previous_id=child.pk)
        self.assertTrue(leaf.collect_then_deliver)
        self.assertEqual(leaf.parent, child)

    @override_settings(FEED_REPORT_PUBLIC_BASE="https://app.example.test")
    def test_embedded_report_revision_rejects_other_users_and_stale_tabs(self):
        feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.owner)
        self.ask("每天的摘要改到晚上")
        job = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, feed=feed, created_via="chat",
                                            retain_context=True, report_only=True, spec={"kind": "report"})
        card = self.finish(job, "enabled")
        self.client.force_login(self.other)
        self.assertEqual(self.revise(job).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.revise(job, api_url="https://new.example.test").status_code, 400)
        self.assertEqual(self.revise(job, authentication={"type": "none"}).status_code, 400)
        self.thread.kb = KnowledgeBase.objects.create(name="受限", slug="scope", created_by=self.other,
                                                       visibility="individual")
        self.thread.save(update_fields=["kb"])
        self.assertEqual(self.revise(job).status_code, 404)
        self.assertFalse(job.revisions.exists())
        self.thread.kb = None
        self.thread.save(update_fields=["kb"])
        self.assertEqual(self.revise(job).status_code, 202)
        child = job.revisions.get()
        self.assertTrue(child.report_only)
        self.assertFalse(child.collect_then_deliver)
        # Simulate a stale second tab even after the worker has finished.
        child.status = "ready"
        child.save(update_fields=["status"])
        self.assertEqual(self.revise(job).status_code, 400)
        card.refresh_from_db()
        self.assertEqual(card.draft, child)
        self.assertEqual(job.revisions.count(), 1)

    def test_embedded_credentials_never_leak_to_text_and_drop_on_host_change(self):
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory()))))
        self.client.force_login(self.owner)
        text = "每天读取 https://price.example.test/api"
        job = chat.prepare(self.ask(text), text=text)
        card = self.finish(job, "needs_info")
        token = "example-token-934"
        response = self.revise(job, api_url=job.api_url + "?access_token=" + token)
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(token, response.content.decode())
        self.assertFalse(job.revisions.exists())
        response = self.revise(job, api_url=job.api_url, authentication={"type": "bearer", "token": token})
        self.assertEqual(response.status_code, 202)
        self.assertNotIn(token, response.content.decode())
        card.refresh_from_db()
        child = card.draft
        self.assertTrue(child.credential_id and child.header_env)
        self.assertNotIn(token, child.feedback + child.prompt)
        child.status = "ready"
        child.save(update_fields=["status"])
        change = "接口改为 https://other.example.test/api"
        leaf = chat.prepare(self.ask(change), text=change, previous_id=child.pk)
        self.assertFalse(leaf.credential_id or leaf.header_env)

    def test_edit_outside_embedded_chat_does_not_rebind_the_message(self):
        self.client.force_login(self.owner)
        text = "采集 https://example.test/stock"
        job = chat.prepare(self.ask(text), text=text)
        card = self.finish(job)
        self.assertEqual(self.revise(job, via_chat=False).status_code, 202)
        card.refresh_from_db()
        self.assertEqual(card.draft, job)
