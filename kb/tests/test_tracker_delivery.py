from __future__ import annotations

import json
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from kb import connector_agent, feed_reports as reports
from kb.models import (ConnectorDraft, Document, FeedReportPlan, KbTracker,
                       KnowledgeBase, KnowledgeFeed, TrackerItem)
from kb.report_sources import TrackerReportSource
from kb.tests.test_connector import FakeModel, call

WORKFLOW = "https://fixture.logic.azure.com/workflows/test/triggers/manual/paths/invoke?sig=fixture"
ZONE = ZoneInfo("Asia/Shanghai")


def daily_spec(**extra):
    return {"title": "Contract report", "columns": [{"field": "Contract", "label": "Contract"}],
            "range": {"mode": "all"}, "schedule": {"mode": "cron", "cron": "0 9 * * *", "timezone": "Asia/Shanghai"},
            "delivery": {"kind": "email", "recipient": "owner@example.test"}, **extra}


@override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
class TrackerDeliveryTests(TestCase):
    def setUp(self):
        private_dir = tempfile.TemporaryDirectory()
        self.addCleanup(private_dir.cleanup)
        self.enterContext(override_settings(DATA_DIR=Path(private_dir.name)))
        self.enterContext(patch("kb.collector_api.start_async"))
        self.owner = get_user_model().objects.create_user("personal-owner")
        self.other = get_user_model().objects.create_user("other-admin", is_staff=True)
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="Contract register", slug="合同记录", visibility="individual",
                                               is_folder=True, created_by=self.owner)
        self.child = KnowledgeBase.objects.create(parent=self.kb, name="Originals", slug="originals")
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True,
                                               fields=[{"label": "Contract"}, {"label": "Expiry"}])
        self.page = reverse("kb:tracker_delivery", args=[self.kb.slug])

    def row(self, name, expiry, *, kb=None, status="done", document=None, **fields):
        doc = document or Document.objects.create(kb=kb or self.child, original_name=name, status="completed")
        return self.tracker.rows.create(document=doc, status=status, values={"Contract": name, "Expiry": expiry}, **fields)

    def post(self, plan_id, **data):
        url = reverse("kb:tracker_delivery_action", args=[self.kb.slug, plan_id])
        return self.client.post(url, data, content_type="application/json")

    def plan(self):
        plan_id = uuid.uuid4()
        result = self.post(plan_id, action="settings", email_workflow_url=WORKFLOW)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertNotIn(WORKFLOW, result.content.decode())
        return FeedReportPlan.objects.get(pk=plan_id)

    def prepare(self, plan, spec):
        response = self.post(plan.pk, prompt="Set up a delivery for the contract register.")
        self.assertEqual(response.status_code, 200, response.content)
        job = ConnectorDraft.objects.get(pk=response.json()["job"]["id"])
        preview_tool = "preview_triggered_report" if "trigger" in spec else "preview_scheduled_report"
        model = FakeModel([call(preview_tool, {"report": spec})])
        with patch("kb.agent._get_llm", return_value=model):
            job = connector_agent.run(job.pk)
        self.assertEqual(job.status, "ready", job.error or str(job.events))
        self.assertEqual(json.loads(model.messages[0][1].content)["tracker_fields"], ["Contract", "Expiry"])
        self.assertNotIn("probe_api", model.tools)
        self.assertNotIn("show_data_preview", model.tools)
        self.assertIn("preview_triggered_report", model.tools)
        return job

    def approve(self, job):
        result = self.client.post(reverse("kb:connector_enable", args=[job.pk]), {}, content_type="application/json")
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["tracker_plan_id"], str(job.tracker_plan_id))
        return FeedReportPlan.objects.get(pk=job.tracker_plan_id)

    def test_chat_preview_approval_delivery_and_independent_pauses_without_a_feed(self):
        self.row("A", "2027-03-31")
        self.assertContains(self.client.get(reverse("kb:manage_detail", args=[self.kb.slug])), self.page)
        self.assertContains(self.client.get(reverse("kb:tracker", args=[self.kb.slug])), self.page)
        self.assertContains(self.client.get(self.page), "定时投递")
        self.assertFalse(FeedReportPlan.objects.exists())
        with patch("kb.feed_reports.post_workflow", return_value=202) as mail:
            plan = self.plan()
            job = self.prepare(plan, daily_spec())
            self.assertEqual(job.preview["preview"], [{"Contract": "A"}])
            preview = self.client.get(reverse("kb:report_preview_download", args=[job.pk]))
            self.assertEqual(preview.status_code, 200)
            plan = self.approve(job)
            other_plan = self.approve(self.prepare(self.plan(), daily_spec(title="Second report")))
            self.assertTrue(self.post(other_plan.pk, action="pause").json()["ok"])
            mail.assert_not_called()
            self.row("Uploaded later", "2028-03-01")
            self.assertEqual(reports.run_due(plan.next_run_at)[0].status, "accepted")
            self.assertEqual(reports.run_due(plan.next_run_at), [])
            self.assertEqual(mail.call_count, 1)
            body = mail.call_args.args[1]
            self.assertEqual(body["t"], "owner@example.test")
            self.assertIn("Uploaded later", body["b"])
            delivery = plan.deliveries.get()
            link = reports.download_link(delivery, "https://reports.example.test").split(".test")[1]
            self.assertEqual(self.client.get(link).status_code, 200)
            self.assertEqual(Client().get(link).status_code, 404)
            self.assertFalse(KnowledgeFeed.objects.exists())
            self.assertTrue(self.post(plan.pk, action="pause").json()["ok"])
            self.assertTrue(self.post(plan.pk, action="resume").json()["ok"])
            self.tracker.set_enabled(False)
            self.assertEqual(reports.run_due(plan.next_run_at + timedelta(days=2)), [])
            self.assertEqual(mail.call_count, 1)
        self.assertFalse(self.tracker.report_plans.filter(enabled=True).exists())
        self.assertEqual(self.client.get(self.page).status_code, 404)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.tracker.set_enabled(True)
        self.assertFalse(self.tracker.report_plans.filter(enabled=True).exists())

    def test_custom_digest_makes_one_decision_per_check_over_current_records(self):
        from kb.tests.test_report_digest import CONFIG
        for index in range(7):
            self.row("Routine " + str(index), "2035-01-01")
        contract = self.row("Lease A", "2027-06-01")
        spec = daily_spec(columns=[{"label": field, "field": field} for field in ("Contract", "Expiry")],
                          trigger={"condition": {"digest": "提醒仍在台账中、三个月后到期的合同。"}})
        inputs = []
        def judge(config, messages):
            request = json.loads(messages[-1]["content"])
            inputs.append(request)
            # Script the provider's judgment and verify which real rows and clock it received.
            matched = request["check_local_date"] == "2027-03-01" and ["Lease A", "2027-06-01"] in request["report_rows"]
            return json.dumps({"send": matched, "reason": "Lease A meets the reminder condition." if matched else "No contract qualifies.",
                               "summary": "Review Lease A." if matched else ""})
        with patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                patch("kb.report_digest._call_digest_model", side_effect=judge) as model, \
                patch("kb.feed_reports.post_workflow", return_value=202) as mail:
            plan = self.plan()
            job = self.prepare(plan, spec)
            self.assertEqual(model.call_count, 1)
            self.assertIn("explanation", job.preview["trigger_evaluation"])
            self.assertEqual(job.spec["range"]["mode"], "all")
            plan = self.approve(job)
            self.assertEqual(model.call_count, 1)
            mail.assert_not_called()
            at = datetime(2027, 3, 1, 9, tzinfo=ZONE)
            FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=at)
            delivered = reports.run_due(at)[0]
            self.assertEqual(delivered.status, "accepted", delivered.error)
            self.assertEqual(model.call_count, 2)
            self.assertEqual(len(inputs[-1]["report_rows"]), 8)
            self.assertEqual(inputs[-1]["check_local_date"], "2027-03-01")
            self.assertEqual(inputs[-1]["timezone"], "Asia/Shanghai")
            self.assertIn(["Lease A", "2027-06-01"], inputs[-1]["report_rows"])
            self.assertEqual(set(inputs[-1]["columns"]), {"Contract", "Expiry"})
            self.assertNotIn(WORKFLOW, str(inputs))
            self.assertTrue(delivered.digest["decision"]["send"])
            self.assertIn("Review Lease A.", mail.call_args.args[1]["b"])
            self.assertEqual(reports.run_due(at), [])
            contract.values["Expiry"] = "2028-06-01"
            contract.save(update_fields=["values", "updated_at"])
            skipped = reports.run_due(at + timedelta(days=1))[0]
            self.assertEqual(skipped.status, "skipped")
            self.assertFalse(skipped.digest["decision"]["send"])
            self.assertEqual(skipped.digest["decision"]["reason"], "No contract qualifies.")
            self.assertIn(["Lease A", "2028-06-01"], inputs[-1]["report_rows"])
            self.assertEqual(model.call_count, 3)
            self.assertEqual(mail.call_count, 1)
            self.assertFalse(skipped.content)
            model.side_effect = None
            model.return_value = '{"send":"yes","reason":"maybe","summary":"some"}'
            failed = reports.run_due(at + timedelta(days=2))[0]
            self.assertEqual(failed.status, "failed")
            self.assertEqual(mail.call_count, 1)
            self.assertEqual(reports.run_due(at + timedelta(days=2)), [])

    def test_empty_report_can_be_the_users_digest_condition(self):
        from kb.tests.test_report_digest import CONFIG
        spec = daily_spec(trigger={"condition": {"digest": "Send if no records were registered."}},
                          digest={"enabled": False}, delivery={"kind": "teams"})
        plan = self.plan()
        self.post(plan.pk, action="settings", teams_workflow_url=WORKFLOW)
        reply = '{"send":true,"reason":"No records today","summary":"The register is empty."}'
        with patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                patch("kb.report_digest._call_digest_model", return_value=reply) as model, \
                patch("kb.feed_reports.post_workflow", return_value=202) as teams:
            job = self.prepare(plan, spec)
            self.assertTrue(job.preview["trigger_evaluation"]["matched"])
            plan = self.approve(job)
            delivery = reports.run_due(plan.next_run_at)[0]
            self.assertEqual(delivery.status, "accepted", delivery.error)
            self.assertTrue(delivery.digest["decision"]["send"])
            self.assertEqual(teams.call_count, 1)
            self.assertEqual(json.loads(model.call_args.args[1][-1]["content"])["report_rows"], [])

    def test_latest_source_keeps_all_spreadsheet_rows_and_groups_documents(self):
        self.row("Old contract", "2026-01-01")
        book = Document.objects.create(kb=self.child, original_name="Contracts.xlsx", status="completed")
        for pos in (2, 3):
            self.row(str(pos), "2026-02-10", document=book, source_sheet="Sheet", source_row=pos)
        self.row("Unapproved", "2026-01-01", status="proposed")
        discarded = self.row("Discarded", "2026-01-01").document
        discarded.status = Document.Status.SUPERSEDED
        discarded.save(update_fields=["status"])
        source = TrackerReportSource(self.plan())
        latest = reports.normalize(daily_spec(range={"mode": "latest"}), source)
        self.assertEqual(reports.table(source, latest)[1], [{"Contract": "2"}, {"Contract": "3"}])
        item = TrackerItem.objects.create(name="Contracts A+B", tracker=self.tracker)
        Document.objects.create(original_name="appendix", kb=self.child, tracker_item=item, status="completed")
        self.tracker.rows.create(item=item, status="done", values={"Contract": "Combined"})
        self.assertEqual(reports.table(source, latest)[1], [{"Contract": "Combined"}])
        self.assertEqual(len(reports.table(source, reports.normalize(daily_spec(), source))[1]), 4)

    def test_only_the_plan_owner_can_read_change_or_reuse_a_workflow(self):
        self.kb.visibility = "shared"
        self.kb.save(update_fields=["visibility"])
        self.client.force_login(self.other)
        plan = self.plan()
        signed_in_reader = self.owner
        self.client.force_login(signed_in_reader)
        self.assertEqual(self.client.get(self.page).status_code, 404)
        self.assertEqual(self.post(plan.pk, action="pause").status_code, 404)
        manager = get_user_model().objects.create_user("second-manager", is_staff=True)
        self.client.force_login(manager)
        self.assertEqual(self.client.get(self.page + "?plan=" + str(plan.pk)).status_code, 404)
        self.assertEqual(self.post(plan.pk, action="settings", teams_workflow_url=WORKFLOW).status_code, 404)
        self.assertEqual(self.post(plan.pk, prompt="Reuse the other user's workflow").status_code, 404)
        self.assertContains(self.client.get(self.page), "新建投递计划")

    def test_hidden_sources_fields_and_changed_access_are_rechecked(self):
        self.kb.visibility = "shared"; self.kb.category = "business"; self.kb.active_fields = ["Contract"]
        self.kb.save(update_fields=["visibility", "category", "active_fields"])
        self.client.force_login(self.other)
        self.row("PUBLIC", "HIDDEN_FIELD")
        private_child = KnowledgeBase.objects.create(parent=self.kb, name="Private", slug="private",
                                                   visibility="individual", created_by=self.owner)
        # Old imports may retain individual children inside a shared library.
        KnowledgeBase.objects.filter(pk=private_child.pk).update(visibility="individual")
        item = TrackerItem.objects.create(tracker=self.tracker, name="Mixed sources")
        for library in (self.child, private_child):
            Document.objects.create(kb=library, tracker_item=item, original_name="proof", status="completed")
        self.tracker.rows.create(item=item, status="done", values={"Contract": "MIXED_SECRET"})
        self.row("PRIVATE_RECORD", "2027-01-01", kb=private_child)
        plan = self.plan()
        source = TrackerReportSource(plan)
        data = json.dumps(reports.available(source))
        for value in ("MIXED_SECRET", "PRIVATE_RECORD", "HIDDEN_FIELD", "Expiry"):
            self.assertNotIn(value, data)
        self.assertEqual(reports.table(source, reports.normalize(daily_spec(), source))[1], [{"Contract": "PUBLIC"}])
        with self.assertRaises(ValueError):
            reports.normalize(daily_spec(columns=[{"label": "Date", "field": "Expiry"}]), source)
        def revoke(*args, **kwargs):
            KnowledgeBase.objects.filter(pk=self.child.pk).update(visibility="individual", created_by=self.owner)
            return b"fixture"
        with patch("kb.feed_reports.workbook", side_effect=revoke), patch("kb.feed_reports.post_workflow") as mail:
            delivery = reports.send(plan, spec=daily_spec(), request_key="rights-changed")
            self.assertEqual(delivery.status, "failed")
            mail.assert_not_called()

    def test_settings_first_or_chat_first_do_not_duplicate_plans_or_leak_workflow_secrets(self):
        plan_id = uuid.uuid4()
        body = self.post(plan_id, prompt="Send email to owner@example.test " + WORKFLOW).json()
        self.assertTrue(body["ok"])
        self.assertNotIn(WORKFLOW, json.dumps(body))
        first = ConnectorDraft.objects.get(pk=body["job"]["id"])
        self.assertTrue(first.retain_context)
        self.assertEqual(first.tracker_plan_id, plan_id)
        self.assertNotIn("sig=fixture", first.prompt)
        self.assertTrue(self.post(plan_id, prompt="initial network retry").json()["resume"])
        self.assertEqual(FeedReportPlan.objects.count(), 1)
        self.assertEqual(ConnectorDraft.objects.count(), 1)
        first.status = "answered"; first.save(update_fields=["status"])
        response = self.client.post(reverse("kb:connector_refine", args=[first.pk]),
                                    {"feedback": "Use a weekly schedule"}, content_type="application/json")
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(ConnectorDraft.objects.get(parent=first).tracker_plan_id, plan_id)
        self.assertNotIn("sig=fixture", self.client.get(self.page + "?plan=" + str(plan_id)).content.decode())

    def test_empty_tracker_keeps_declared_fields_and_rejects_invalid_sources(self):
        plan = self.plan()
        source = TrackerReportSource(plan)
        spec = reports.normalize(daily_spec(), source)
        self.assertEqual(reports.table(source, spec, allow_empty=True)[1], [])
        with self.assertRaises(ValueError):
            reports.normalize(daily_spec(schedule={"mode": "after_collection"}), source)
        feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.owner)
        for fields in ({}, {"feed": feed, "tracker": self.tracker}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                FeedReportPlan.objects.create(**fields)
        no_access = get_user_model().objects.create_user("inactive", is_active=False)
        FeedReportPlan.objects.filter(pk=plan.pk).update(created_by=no_access, enabled=True, spec=spec,
            schedule_mode="cron", cron="0 9 * * *", next_run_at=datetime(2027, 1, 1, 9, tzinfo=ZONE))
        with patch("kb.feed_reports.post_workflow") as mail:
            self.assertEqual(reports.run_due(datetime(2027, 1, 1, 9, tzinfo=ZONE))[0].status, "failed")
            mail.assert_not_called()
        plan.refresh_from_db()
        self.assertFalse(plan.enabled)
