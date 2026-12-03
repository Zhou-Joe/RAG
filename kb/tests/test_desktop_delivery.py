from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from kb import feed_reports as reports
from kb.models import ConnectorDraft, DesktopReportNotice, Document, FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed
from kb.report_controls import change


@override_settings(FEED_REPORT_PUBLIC_BASE="")
class DesktopReportTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("report-owner")
        self.peer = get_user_model().objects.create_user("report-peer", is_staff=True)
        self.client.force_login(self.user)
        self.kb = KnowledgeBase.objects.create(name="园区", slug="park-desktop", visibility="individual",
                                               category="business", created_by=self.user)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label":"Count"},{"label":"Name"}])
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, mode="push", created_by=self.user)
        self.row = self.tracker.rows.create(status="done", feed=self.feed, external_id="one", values={"Name":"船","Count":8})
        self.spec = {"kind":"report", "title":"今日客流", "columns":[{"label":"游客","field":"Count"}],
                     "range":{"mode":"all"}, "schedule":{"mode":"cron","cron":"0 9 * * *","timezone":"Asia/Shanghai"}}
        self.job = ConnectorDraft.objects.create(user=self.user, feed=self.feed, kb=self.kb, prompt="每天提醒我")
        self.updates = reverse("kb:desktop_report_updates")

    def approve(self):
        self.job.spec, self.job.preview = reports.preview(self.job, self.spec)
        self.assertTrue(self.job.preview["delivery"]["configured"])
        self.job.status = "ready"
        self.job.save()
        reports.approve(self.job, self.user)
        return FeedReportPlan.objects.get(feed=self.feed)

    def due(self, plan, at):
        FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=at)
        return reports.run_due(at)[0]

    @override_settings(FEED_REPORT_PUBLIC_BASE="http://127.0.0.1:8000")
    def test_explicit_desktop_needs_no_public_url_or_workflow_question(self):
        reports.configure(self.user, self.feed, {"kind":"desktop"})
        state = reports.summary(self.feed)
        self.assertEqual((state["kind"], state["missing"]), ("desktop", []))
        self.assertTrue(reports.redundant_workflow_question({"key":"workflow_url","label":"工作流 URL"},state))
        self.assertFalse(reports.redundant_workflow_question({"key":"teams_workflow_url","label":"Teams 工作流 URL"},state))

    def test_unconfigured_plan_preview_approval_resume_and_offline_download(self):
        self.assertFalse(FeedReportPlan.objects.exists())
        plan = self.approve()
        self.assertEqual(plan.spec["delivery"], {"kind":"desktop"})
        self.assertFalse(DesktopReportNotice.objects.exists())
        change(self.user, self.feed, {"action":"pause"})
        change(self.user, self.feed, {"action":"resume"})
        with patch("kb.feed_reports.post_workflow") as external, patch("kb.feed_reports.download_link") as public:
            at = timezone.now()
            delivery = self.due(plan, at)
            self.assertEqual(delivery.status, "accepted", delivery.error)
            self.assertEqual(reports.run_due(at), [])
            external.assert_not_called()
            public.assert_not_called()
        notice = DesktopReportNotice.objects.get()
        self.assertEqual(notice.delivery, delivery)
        self.assertTrue(self.client.get(self.updates).json()["identify"])
        listing = self.client.get(self.updates, {"user":self.user.pk}).json()
        self.assertEqual(listing["items"], [{"id":notice.pk, "title":"今日客流"}])
        self.assertEqual(self.client.get(self.updates, {"user":self.user.pk,"after":listing["cursor"]}).json()["items"], [])
        url = reverse("kb:desktop_report_file", args=[notice.pk, "xlsx"])
        self.assertContains(self.client.get(reverse("kb:desktop_reports")), url)
        download = self.client.get(url)
        book = load_workbook(BytesIO(download.content), read_only=True)
        try:
            self.assertEqual(list(book.active.values), [("游客",),(8,)])
        finally:
            book.close()
        self.client.force_login(self.peer)
        self.assertTrue(self.client.get(self.updates, {"user":self.user.pk}).json()["identify"])
        self.assertEqual(self.client.get(self.updates, {"user":self.peer.pk}).json()["items"], [])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.user)
        self.kb.active_fields = ["Name"]
        self.kb.save(update_fields=["active_fields"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(self.updates, {"user":self.user.pk}).json()["items"], [])
        self.client.logout()
        self.assertEqual(self.client.get(self.updates).status_code, 401)

    def test_conditional_tracker_only_publishes_once_per_match_and_hides_expired_files(self):
        self.spec["trigger"] = {"condition":{"field":"游客","op":"gt","value":10},"notify":"on_enter"}
        doc = Document.objects.create(kb=self.kb, original_name="客流.pdf", status="completed")
        self.tracker.rows.create(document=doc,status="done",values={"Count":2})
        plan = FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user, enabled=True,
                    schedule_mode="cron", cron="* * * * *", spec=self.spec)
        at = timezone.now() - timedelta(minutes=4)
        self.assertEqual(self.due(plan,at).status, "skipped")
        self.assertFalse(DesktopReportNotice.objects.exists())
        self.row.values = {"Count":12}
        self.row.save()
        result = self.due(plan,at+timedelta(minutes=1))
        self.assertEqual(result.status, "accepted", result.error)
        self.assertTrue(result.desktop_notice.conditional)
        self.assertEqual(self.due(plan,at+timedelta(minutes=2)).status, "skipped")
        self.assertEqual(DesktopReportNotice.objects.count(),1)
        result.expires_at = at
        result.save(update_fields=["expires_at"])
        self.assertEqual(self.client.get(reverse("kb:desktop_report_file",args=[result.desktop_notice.pk,"xlsx"])).status_code,404)
        self.assertEqual(self.client.get(self.updates, {"user":self.user.pk}).json()["items"], [])

    def test_m365_channels_share_the_generated_file_and_desktop_survives_webhook_failure(self):
        workflow = "https://t.logic.azure.com/workflows/x/triggers/manual/paths/invoke?sig=fixture"
        for channel in ("teams", "email"):
            with self.subTest(channel=channel):
                plan = reports.configure(self.user, self.feed, {"kind":channel,"url":workflow,
                                         "recipient":"fixture@example.test","public_base":"https://reports.example.test"})
                with patch("kb.feed_reports.post_workflow", return_value=202) as post:
                    run = reports.send(plan, spec=self.spec, request_key=channel)
                    replay = reports.send(plan, spec=self.spec, request_key=channel)
                    self.assertEqual(run.status,"accepted",run.error)
                    self.assertEqual(run.pk, replay.pk)
                    post.assert_called_once()
                    self.assertEqual(run.desktop_notice.recipient_id, self.user.pk)
        with patch("kb.feed_reports.post_workflow", side_effect=ValueError("network unavailable")):
            failed = reports.send(plan, spec=self.spec, request_key="retry-example")
        self.assertEqual(failed.status,"unknown")
        url = reverse("kb:desktop_report_file", args=[failed.desktop_notice.pk,"xlsx"])
        self.assertEqual(self.client.get(url).content, bytes(failed.content))
        self.assertEqual(DesktopReportNotice.objects.count(),3)
