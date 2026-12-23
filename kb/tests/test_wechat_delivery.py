"""Exercise real delivery, approval, condition, and iLink receiver paths with no network."""
import json
from datetime import timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.management import call_command
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import WeChatConnection
from kb import feed_reports as reports, report_controls, wechat_ilink as ilink, wechat_reports
from kb.models import (ConnectorDraft, DesktopReportNotice, FeedReportPlan, KbTracker, KnowledgeBase,
                       KnowledgeFeed, SiteConfig)
from kb.wechat_connection import State, seal, set_enabled, unseal


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False, FEED_REPORT_PUBLIC_BASE="")
class WeChatDeliveryTests(TransactionTestCase):
    def setUp(self):
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory()))))
        self.post = self.enterContext(patch("kb.feed_reports.post_workflow", side_effect=AssertionError))
        self.public = self.enterContext(patch("kb.feed_reports.download_link", side_effect=AssertionError))
        self.send = self.enterContext(patch.object(ilink, "send_text"))
        self.user = get_user_model().objects.create_user("wx-report")
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name="Park", slug="park-wx", visibility="individual",
                                               category="business", created_by=self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"Count"},{"label":"Name"}])
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, mode="push", created_by=self.user)
        self.row = self.tracker.rows.create(status="done", feed=self.feed, external_id="one", values={"Name":"Boat","Count":8})
        self.spec = {"kind":"report", "title":"今日客流", "columns":[{"label":"游客","field":"Count"}],
                     "range":{"mode":"all"}, "delivery":{"kind":"wechat"},
                     "schedule":{"mode":"cron","cron":"0 9 * * *","timezone":"Asia/Shanghai"}}
        self.job = ConnectorDraft.objects.create(user=self.user, feed=self.feed, kb=self.kb, prompt="微信提醒")
        SiteConfig.objects.update_or_create(defaults={"wechat_enabled":True})
        self.link = WeChatConnection(user=self.user, state=State.CONNECTED, linked_at=timezone.now()-timedelta(days=3),
                                     peer_id="user@im.wechat", bot_id="test@im.bot")
        self.context()

    def context(self, hours=1):
        config = {"token":"owner-secret", "base":ilink.DEFAULT_BASE_URL, "cursor":"",
                  "bot":self.link.bot_id, "peer":self.link.peer_id}
        if hours is not None:
            config.update(reply_at=(timezone.now()-timedelta(hours=hours)).timestamp(), reply_context="private-context")
        self.link.encrypted_config = seal(self.link, config, create=True)
        self.link.save()

    def approve(self):
        self.job.spec, self.job.preview = reports.preview(self.job, self.spec)
        self.assertTrue(self.job.preview["delivery"]["configured"])
        self.assertNotIn("private-context", json.dumps(self.job.preview))
        self.job.status = "ready"
        self.job.save()
        reports.approve(self.job, self.user)
        return FeedReportPlan.objects.get(feed=self.feed)

    def due(self, plan, at=None):
        at = at or timezone.now()
        FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=at)
        return reports.run_due(at)[0]

    def tearDown(self):
        self.post.assert_not_called()
        self.public.assert_not_called()

    def test_scheduled_approval_and_resume_no_flow_or_site(self):
        reports.configure(self.user, self.feed, {"kind":"wechat"})
        self.assertEqual(reports.summary(self.feed)["missing"], [])
        plan = self.approve()
        report_controls.change(self.user, self.feed, {"action":"pause"})
        report_controls.change(self.user, self.feed, {"action":"resume"})
        delivery = self.due(plan)
        self.assertEqual(delivery.status, "accepted", delivery.error)
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[:4],
                         ("owner-secret", ilink.DEFAULT_BASE_URL, "user@im.wechat", "private-context"))
        self.assertIn("游客：8", self.send.call_args.args[4])
        self.assertIn("收件箱", self.send.call_args.args[4])
        self.assertFalse(delivery.token_digest)
        self.assertEqual(delivery.desktop_notice.recipient, self.user)
        self.assertFalse(reports.run_due())
        self.assertEqual(self.send.call_count, 1)

    @override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
    def test_trigger_filters_nonmatches_and_debounces(self):
        self.spec["trigger"] = {"condition":{"field":"游客","op":"gt","value":10},"notify":"on_enter"}
        plan = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, enabled=True,
                                            schedule_mode="cron", cron="* * * * *", spec=self.spec)
        at = timezone.now()-timedelta(minutes=5)
        self.assertEqual(self.due(plan, at).status, "skipped")
        self.send.assert_not_called()
        self.tracker.rows.create(status="done", feed=self.feed, external_id="two", values={"Count":14})
        delivery = self.due(plan, at+timedelta(minutes=1))
        self.assertEqual(delivery.status, "accepted", delivery.error)
        self.assertEqual(self.due(plan, at+timedelta(minutes=2)).status, "skipped")
        self.send.assert_called_once()
        body = self.send.call_args.args[4]
        self.assertIn("条件已满足", body)
        self.assertIn("游客：14", body)
        self.assertNotIn("游客：8", body)
        self.assertIn("https://reports.example.test" + reverse("kb:desktop_report", args=[delivery.desktop_notice.pk]), body)

    def test_expired_context_queues_then_next_real_dm_delivers_saved_report_once(self):
        self.context(25)
        delivery = self.due(self.approve())
        self.assertEqual(delivery.status, wechat_reports.WAITING)
        self.assertTrue(delivery.desktop_notice)
        self.send.assert_not_called()
        self.row.values = {"Count":100}
        self.row.save()
        msg = {"message_type":1, "message_state":2, "message_id":123,
               "from_user_id":self.link.peer_id, "to_user_id":self.link.bot_id, "context_token":"fresh-private",
               "item_list":[{"type":1, "text_item":{"text":"/help"}}]}
        receive = AsyncMock(return_value={"msgs":[msg], "get_updates_buf":""})
        with patch.object(ilink, "get_updates", receive):
            call_command("run_wechat", "--once", stdout=StringIO())
            call_command("run_wechat", "--once", stdout=StringIO())
        self.link.refresh_from_db()
        self.assertNotIn("fresh-private", self.link.encrypted_config)
        self.assertEqual(unseal(self.link)["reply_context"], "fresh-private")
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, "accepted", delivery.error)
        pushes = [call.args for call in self.send.call_args_list if call.args[5].startswith("engenie-report-")]
        self.assertEqual(len(pushes), 1)
        self.assertEqual(pushes[0][3], "fresh-private")
        self.assertIn("游客：8", pushes[0][4])
        self.assertNotIn("100", pushes[0][4].split("游客：")[1])
        self.assertEqual(DesktopReportNotice.objects.count(), 1)

    def test_lost_field_access_reconnect_and_paused_plan_cancel_queued_messages(self):
        plan = self.approve()
        for change in ("fields", "session", "pause"):
            with self.subTest(change=change):
                self.context(None)
                item = self.due(plan)
                self.assertEqual(item.status, wechat_reports.WAITING)
                if change == "fields":
                    self.kb.active_fields = ["Name"]
                    self.kb.save()
                elif change == "session":
                    self.link.session_key = uuid4()
                    self.link.linked_at = timezone.now()
                else:
                    report_controls.change(self.user, self.feed, {"action":"pause"})
                self.context(0)
                wechat_reports.dispatch(item.pk)
                item.refresh_from_db()
                self.assertEqual(item.status, "failed")
                self.send.assert_not_called()
                self.kb.active_fields = None
                self.kb.save()

    def test_unbound_or_disabled_not_configured_no_recipient_override(self):
        for field in ("recipient","url","peer_id"):
            with self.assertRaises(ValueError):
                reports.select_destination({}, {"kind":"wechat", field:"stranger"})
        set_enabled(False)
        state = reports.summary(self.feed, {"kind":"wechat"})
        self.assertEqual(state["missing"], ["wechat_connection"])
        self.assertEqual(state["settings_url"], reverse("accounts:wechat"))
        self.assertNotIn("owner-secret", str(state))
        self.assertNotIn("user@im.wechat", str(state))

    def test_wechat_rejection_waits_for_new_context_unknown_never_retries(self):
        plan = self.approve()
        self.send.side_effect = ilink.ContextRejected("rejected")
        item = self.due(plan)
        self.assertEqual(item.status, wechat_reports.WAITING)
        wechat_reports.dispatch(item.pk)
        self.assertEqual(self.send.call_count, 1)
        self.context(0)
        self.send.side_effect = TimeoutError("owner-secret")
        wechat_reports.dispatch(item.pk)
        item.refresh_from_db()
        self.assertEqual(item.status, "unknown")
        self.assertNotIn("owner-secret", item.error)
        wechat_reports.dispatch(item.pk)
        self.assertEqual(self.send.call_count, 2)

    def test_test_send_queue_is_not_reported_as_sent_and_cannot_repeat(self):
        self.context(None)
        self.approve()
        for _ in range(2):
            result = self.client.post(reverse("kb:report_test", args=[self.job.pk]),
                                      json.dumps({"request_key":"test-one"}), content_type="application/json")
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()["status"], wechat_reports.WAITING)
            self.assertIn("补发", result.json()["message"])
            self.assertTrue(result.json()["desktop_delivered"])
        self.assertEqual(DesktopReportNotice.objects.count(), 1)
        self.send.assert_not_called()

    @override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
    def test_switch_existing_email_without_changing_schedule_or_sending_to_stale_destination(self):
        from kb.tests.test_tracker_delivery import WORKFLOW
        reports.configure(self.user, self.feed, {"kind": "email", "url": WORKFLOW})
        self.spec["delivery"] = {"kind": "email", "recipient": "owner@example.test"}
        plan = self.approve()
        next_run = plan.next_run_at
        url = reverse("kb:report_schedule_control", args=[self.feed.pk])
        data = {"action":"update_delivery", "kind":"wechat", "plan_revision":plan.updated_at.isoformat()}
        change = self.client.post(url, data, content_type="application/json")
        self.assertEqual(change.status_code, 200, change.content)
        self.assertEqual(change.json()["report"]["saved_recipient"], "owner@example.test")
        self.assertNotIn(WORKFLOW, change.content.decode())
        self.send.assert_not_called()
        plan.refresh_from_db()
        self.assertTrue(plan.enabled)
        self.assertEqual(plan.next_run_at, next_run)
        self.job.refresh_from_db()
        self.assertEqual(reports.delivery_context(self.job)["kind"], "wechat")
        test = self.client.post(reverse("kb:report_test", args=[self.job.pk]), {"request_key":"check-now"},
                                content_type="application/json")
        self.assertEqual(test.json()["status"], "accepted", test.content)
        self.send.assert_called_once()
        data["kind"] = "email"
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 400)
        data["plan_revision"] = plan.updated_at.isoformat()
        self.assertEqual(self.client.post(url, data, content_type="application/json").status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(plan.spec["delivery"], self.spec["delivery"])
        self.assertEqual(reports.destination(plan)["url"], WORKFLOW)

    def test_chat_preview_and_tracker_switch(self):
        from kb import connector_agent
        from kb.tests.test_connector import FakeModel, call
        self.job.delete()
        plan_id = uuid4()
        url = reverse("kb:tracker_delivery_action", args=[self.kb.slug, plan_id])
        with patch("kb.collector_api.start_async"):
            result = self.client.post(url, {"prompt":"每天九点微信发客流"}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        model = FakeModel([call("preview_scheduled_report", {"report": self.spec})])
        with patch("kb.agent._get_llm", return_value=model):
            job = connector_agent.run(result.json()["job"]["id"])
        self.assertEqual(job.status, "ready", job.error or str(job.events))
        self.assertEqual(job.preview["delivery"]["kind"], "wechat")
        reports.approve(job, self.user)
        plan = FeedReportPlan.objects.get(pk=plan_id)
        for kind in ("desktop", "wechat"):
            result = self.client.post(url, {"action":"update_delivery", "kind":kind,
                "plan_revision":plan.updated_at.isoformat()}, content_type="application/json")
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual(result.json()["report"]["kind"], kind)
            plan.refresh_from_db()
        self.send.assert_not_called()
        self.assertEqual(self.due(plan).status, "accepted")

    def test_previewing_wechat_does_not_pause_a_running_feed(self):
        from kb import connector_agent
        from kb.tests.test_connector import FakeModel, call
        spec = {**self.spec, "delivery":{"kind":"desktop"}}
        plan = FeedReportPlan.objects.create(feed=self.feed, created_by=self.user, enabled=True,
            schedule_mode="cron", cron="0 9 * * *", spec=spec)
        original = plan.updated_at
        model = FakeModel([call("configure_report_delivery", {"kind":"wechat"}),
                           call("preview_scheduled_report", {"report":{k:v for k,v in spec.items()
                                                                     if k != "delivery"}}, "preview")])
        with patch("kb.agent._get_llm", return_value=model):
            job = connector_agent.run(self.job.pk)
        self.assertEqual(job.status, "ready", job.error or str(job.events))
        self.assertEqual(job.spec["delivery"], {"kind":"wechat"})
        plan.refresh_from_db()
        self.assertTrue(plan.enabled)
        self.assertEqual(plan.spec["delivery"], {"kind":"desktop"})
        self.assertEqual(plan.updated_at, original)
        self.send.assert_not_called()

    def test_expiry_and_unbinding_cancel_even_without_a_new_message(self):
        self.context(None)
        plan = self.approve()
        first = self.due(plan)
        plan.deliveries.filter(pk=first.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
        second = self.due(plan)
        first.refresh_from_db()
        self.assertEqual(first.status, "failed")
        self.assertIn("期限", first.error)
        self.assertEqual(second.status, wechat_reports.WAITING)
        set_enabled(False)
        wechat_reports.expire()
        second.refresh_from_db()
        self.assertEqual(second.status, "failed")
        self.send.assert_not_called()

    def test_context_error_and_summary_size(self):
        with self.assertRaises(ilink.ContextRejected):
            ilink._decode(b'{"ret":-2}')
        with self.assertRaises(ilink.SessionExpired):
            ilink._decode(b'{"ret":-2,"errcode":-14}')
        self.context(None)
        delivery = self.due(self.approve())
        delivery.digest = {"text":"测试摘要"*1200}
        delivery.save(update_fields=["digest"])
        self.context(0)
        wechat_reports.dispatch(delivery.pk)
        self.send.assert_called_once()
        body = self.send.call_args.args[4]
        self.assertLessEqual(len(body.encode()), 3500)
        self.assertIn("测试摘要",body)
        self.assertIn("收件箱",body)


@override_settings(WECHAT_ENABLED=True, LOCAL_ONLY=False)
class WeChatChannelBrowserTests(StaticLiveServerTestCase):
    def test_tracker_owner_can_move_existing_plan_to_wechat(self):
        from django.conf import settings
        from playwright.sync_api import expect, sync_playwright
        from kb.browser_runtime import launch_options
        from kb.tests.test_tracker_delivery import daily_spec

        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory()))))
        owner = get_user_model().objects.create_user("wx-owner")
        kb = KnowledgeBase.objects.create(name="Contracts", slug="wx-channel", visibility="individual",
                                          created_by=owner, is_folder=True)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label":"Contract"}])
        plan = FeedReportPlan.objects.create(tracker=tracker, created_by=owner, enabled=False,
            schedule_mode="manual", spec={"kind":"report", **daily_spec(delivery={"kind":"desktop"},
                                              schedule={"mode":"manual","timezone":"Asia/Shanghai"})})
        SiteConfig.objects.update_or_create(defaults={"wechat_enabled":True})
        WeChatConnection.objects.create(user=owner, state=State.CONNECTED, linked_at=timezone.now(),
                                        peer_id="owner@im.wechat", bot_id="bot@im.bot")
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width":390,"height":844})
                context.add_cookies([{"name":settings.SESSION_COOKIE_NAME,"value":cookie,"url":self.live_server_url}])
                page = context.new_page()
                url = reverse("kb:tracker_delivery", args=[kb.slug], query={"plan":str(plan.pk)})
                page.goto(self.live_server_url + url)
                page.locator("#deliverySettings summary").first.click()
                section = page.locator("#trackerDeliveryChannel")
                select = section.locator("select")
                expect(select).to_have_value("desktop")
                select.select_option("wechat")
                expect(section.locator("a")).to_have_attribute("href", reverse("accounts:wechat"))
                section.locator("button").click()
                expect(page.locator("#trackerPlanDefinition")).to_contain_text("个人微信")
                expect(section.locator("button")).to_be_disabled()
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            finally:
                browser.close()
        plan.refresh_from_db()
        self.assertEqual(plan.spec["delivery"], {"kind":"wechat"})
        self.assertFalse(plan.enabled)
        self.assertFalse(plan.deliveries.exists())
