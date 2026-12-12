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
from langchain_core.messages import AIMessageChunk

from kb import connector_agent, feed_reports as reports
from kb.models import (ConnectorDraft, Document, FeedReportDelivery, FeedReportPlan, KbTracker,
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

    def test_tracker_schedule_uses_current_profile_email_with_plan_recipient(self):
        self.row("A", "2027-03-31")
        original = WORKFLOW.replace("sig=fixture", "sig=personal")
        rotated = WORKFLOW.replace("sig=fixture", "sig=updated")
        self.client.post(reverse("accounts:teams_workflows"), {"email_workflow_url": original})
        plan = self.plan()
        response = self.post(plan.pk, action="settings", email_workflow_source="email")
        self.assertEqual(response.status_code, 200, response.content)
        state = response.json()["report"]
        self.assertEqual(state["email_workflow_source"], "email")
        self.assertTrue(state["task_email_workflow_saved"])
        self.assertNotContains(response, "sig=")
        page = self.client.get(self.page)
        self.assertNotContains(page, "sig=")
        with patch("kb.feed_reports.post_workflow", return_value=202) as post:
            job = self.prepare(plan, daily_spec())
            self.assertNotIn("sig=", json.dumps(job.preview))
            plan = self.approve(job)
            self.client.post(reverse("accounts:teams_workflows"), {"email_workflow_url": rotated})
            post.assert_not_called()
            sent = reports.run_due(plan.next_run_at)[0]
            self.assertEqual(sent.status, "accepted", sent.error)
            post.assert_called_once()
            config, body = post.call_args.args
            self.assertEqual(config["url"], rotated)
            self.assertEqual(body["t"], "owner@example.test")
        self.client.post(reverse("accounts:teams_workflows"), {"remove_email": "on"})
        state = reports.summary(TrackerReportSource(plan), {"kind": "email"})
        self.assertIn("workflow_url", state["missing"])
        self.assertEqual(state["settings_url"], reverse("accounts:profile") + "#teams-workflows")
        self.post(plan.pk, action="settings", email_workflow_source="task")
        plan.refresh_from_db()
        self.assertTrue(plan.enabled)
        self.assertEqual(reports.workflow_bindings(reports.destination(plan))["email"], WORKFLOW)

    def test_tracker_delivery_reuses_private_teams_workflow_without_exposing_url(self):
        self.client.post(reverse("accounts:teams_workflows"), {"chat_workflow_url": WORKFLOW})
        key = uuid.uuid4()
        response = self.post(key, action="settings", teams_workflow_source="chat")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["report"]["teams_workflow_source"], "chat")
        page = self.client.get(self.page)
        self.assertContains(page, 'value="chat" selected')
        self.assertNotContains(page, WORKFLOW)
        self.assertEqual(self.post(key, action="settings", teams_workflow_source="channel").status_code, 400)
        changed = self.post(key, action="settings", teams_workflow_source="task", teams_workflow_url=WORKFLOW)
        self.assertEqual(changed.json()["report"]["teams_workflow_source"], "task")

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

    def test_digest_selection_reaches_real_preview_and_automatic_statistics_skip_the_digest_model(self):
        from kb.tests.test_report_digest import CONFIG
        self.row("Lease", "2027-03-01")
        report = daily_spec(aggregates=[{"op": "count", "field": "Contract", "label": "Total"}])
        for selected in (False, True):
            with self.subTest(selected=selected):
                plan = self.plan()
                model = FakeModel([call("preview_scheduled_report", {"report": report})])
                result = self.post(plan.pk, prompt="每天汇总合同数量", digest_requested=selected)
                self.assertEqual(result.status_code, 200, result.content)
                self.assertIs(result.json()["job"]["digest_requested"], selected)
                with patch("kb.agent._get_llm", return_value=model), \
                        patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                        patch("kb.report_digest._call_digest_model", return_value="本期共一份合同。") as digest, \
                        patch("kb.feed_reports.post_workflow") as mail:
                    job = connector_agent.run(result.json()["job"]["id"])
                self.assertEqual(job.status, "ready", job.error or job.events)
                self.assertIs(job.spec.get("digest", {}).get("enabled", False), selected)
                self.assertEqual(digest.call_count, int(selected))
                self.assertEqual(job.preview["preview"][0]["Total"], 1)
                if selected:
                    self.assertIn("用户在本轮选择了 EnGenie Digest", model.messages[0][0].content)
                    self.assertEqual(job.spec["digest"]["language"], "zh-hans")
                    self.assertEqual(job.preview["digest_preview"]["text"], "本期共一份合同。")
                mail.assert_not_called()
                plan.refresh_from_db()
                self.assertFalse(plan.enabled)

    def test_request_to_confirm_requires_a_real_preview_in_the_same_turn(self):
        text = '日报已准备。请在页面确认启用该定时任务。'
        for answer in (text, json.dumps({'answer':text}, ensure_ascii=False)):
            with self.subTest(answer=answer):
                plan = self.plan()
                created = self.post(plan.pk, prompt="每天九点投递合同清单")
                model = FakeModel([AIMessageChunk(content=answer),
                                   call("preview_scheduled_report", {"report":daily_spec()})])
                with patch("kb.agent._get_llm", return_value=model):
                    job = connector_agent.run(created.json()['job']['id'])
                self.assertEqual(job.status, 'ready', job.error)
                self.assertTrue(job.preview['valid'])
                self.assertEqual((job.metrics['calls'],job.metrics['tools']), (2,1))
                self.assertNotIn('list_delivery_documents', model.tools)
                plan.refresh_from_db()
                self.assertFalse(plan.enabled)
                self.assertFalse(plan.deliveries.exists())

    def test_discovery_batch_leaves_a_tool_call_for_the_preview(self):
        plan = self.plan()
        created = self.post(plan.pk, prompt="每天汇总合同")
        discovery = AIMessageChunk(content='', tool_calls=[
            {'name':'inspect_report_data', 'id':f'read-{i}', 'args':{}} for i in range(5)])
        model = FakeModel([discovery, call('preview_scheduled_report', {'report':daily_spec()}, 'finish')])
        with patch("kb.connector_agent.MAX_TOOLS",4), patch("kb.agent._get_llm",return_value=model):
            job = connector_agent.run(created.json()['job']['id'])
        self.assertEqual(job.status,'ready',job.error)
        self.assertEqual(job.metrics['tools'],4)
        self.assertEqual({m.tool_call_id for m in model.messages[1] if m.type=='tool'}, {f'read-{i}' for i in range(5)})
        self.assertFalse(plan.deliveries.exists())

    def test_overview_only_offers_review_for_the_current_draft(self):
        plan = self.plan()
        first = self.prepare(plan, daily_spec())
        self.assertEqual(self.client.get(self.page, {'plan':plan.pk}).context['tracker_overview']['phase'], 'preview')
        ConnectorDraft.objects.create(user=self.owner,tracker_plan=plan,parent=first,prompt='Change the time',
                                      feedback='Change the time',status='needs_info')
        self.assertEqual(self.client.get(self.page, {'plan':plan.pk}).context['tracker_overview']['phase'], 'draft')
        with self.assertRaisesMessage(ValueError,'最新一轮'):
            reports.approve(first,self.owner)

    def test_digest_mode_survives_clarification_and_respects_an_explicit_switch(self):
        plan = self.plan()
        response = self.post(plan.pk, prompt="帮我解读异常", digest_requested=True)
        job = ConnectorDraft.objects.get(pk=response.json()["job"]["id"])
        for supplied, expected in (({}, True), ({"digest_requested": False}, False)):
            job.status = "needs_info"
            job.save(update_fields=["status"])
            result = self.client.post(reverse("kb:connector_refine", args=[job.pk]),
                                      {"feedback": "查看全部合同", **supplied}, content_type="application/json")
            self.assertEqual(result.status_code, 202, result.content)
            job = ConnectorDraft.objects.get(pk=result.json()["job"]["id"])
            self.assertIs(job.digest_requested, expected)

    def test_digest_launcher_scopes_choices_by_library_source_and_ownership(self):
        entry = reverse("kb:digest_start")
        direct = reverse("kb:tracker_delivery", args=[self.kb.slug], query={"edit": "digest"})
        self.assertRedirects(self.client.get(entry), direct, fetch_redirect_response=False)
        self.assertFalse(FeedReportPlan.objects.exists())
        feed = KnowledgeFeed.objects.create(kb=self.kb, name="My collection", created_by=self.owner)
        other_feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.other)
        private = KnowledgeBase.objects.create(name="Someone else's tracker", slug="inaccessible",
                                               visibility="individual", created_by=self.other)
        KbTracker.objects.create(kb=private, enabled=True)
        standalone = KnowledgeBase.objects.create(name="My standalone", slug="standalone",
                                                  visibility="individual", created_by=self.owner)
        KbTracker.objects.create(kb=standalone, enabled=True)
        choices = self.client.get(entry)
        self.assertContains(choices, self.kb.name)
        self.assertContains(choices, "My standalone")
        self.assertNotContains(choices, private.name)
        self.assertNotContains(choices, str(other_feed.pk))
        self.assertContains(choices, reverse("kb:connector_builder", query={"feed": feed.pk, "edit": "digest"}).replace("&", "&amp;"))
        self.assertRedirects(self.client.get(entry, {"kb": standalone.slug}),
                             reverse("kb:tracker_delivery", args=[standalone.slug], query={"edit": "digest"}),
                             fetch_redirect_response=False)
        scoped = self.client.get(entry, {"kb": self.kb.slug})
        self.assertContains(scoped, str(feed.pk))
        self.assertNotContains(scoped, standalone.name)
        no_access = get_user_model().objects.create_user("no-reports")
        self.client.force_login(no_access)
        self.assertContains(self.client.get(entry, {"kb": private.slug}), "先在你管理的知识库启用追踪表")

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
        closed = self.client.get(self.page, {"plan": plan.pk})
        self.assertContains(closed, "追踪表已关闭")
        self.assertNotContains(closed, 'id="trackerDeliveryToggle"')
        self.assertNotContains(closed, 'id="composerForm"')
        self.assertEqual(closed.context["tracker_plan"].pk, plan.pk)
        self.assertEqual(closed.context["tracker_runs"]["items"][0]["status"], "accepted")
        activity = reverse("kb:tracker_delivery_activity", args=[self.kb.slug, plan.pk])
        self.assertFalse(self.client.get(activity).json()["tracker_enabled"])
        self.assertEqual(self.post(plan.pk, action="resume").status_code, 400)
        self.assertEqual(self.client.get(link).status_code, 404)
        self.tracker.set_enabled(True)
        self.assertFalse(self.tracker.report_plans.filter(enabled=True).exists())

    def test_delivery_page_without_a_tracker_offers_document_plan_without_creating_one(self):
        self.tracker.delete()
        response = self.client.get(self.page, {"new": "1"})
        self.assertContains(response, "新增文档周报")
        self.assertContains(response, 'id="connectorNew"')
        self.assertFalse(KbTracker.objects.filter(kb=self.kb).exists())
        self.assertFalse(FeedReportPlan.objects.exists())
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.page).status_code, 404)

    def test_live_document_plan_discovers_reads_extracts_and_sends_without_tracker(self):
        from django.utils import timezone
        from kb import report_documents
        from kb.desktop_reports import visible

        self.tracker.delete()
        def report(name, text):
            return Document.objects.create(kb=self.child, original_name=name, md_content=text,
                                           description="daily costs", status="completed")

        first = report("First.txt", "Maintenance costs: 30")
        outside = report("Old.txt", "Maintenance costs: 1000")
        Document.objects.filter(pk=outside.pk).update(created_at=timezone.now()-timedelta(days=20))
        window = {"mode":"days", "days":7}
        spec = daily_spec(range=window, delivery={"kind":"desktop"},
                          documents={"fields":["cost"], "instructions":"Extract maintenance costs.", "query":"costs"},
                          columns=[{"label":"Cost", "field":"cost"}],
                          aggregates=[{"label":"Total", "field":"Cost", "op":"sum"}])
        response = self.post(uuid.uuid4(), prompt="Send a weekly total for new cost reports.")
        self.assertEqual(response.status_code, 200, response.content)
        model = FakeModel([call("list_delivery_documents", {"window":window}),
                           call("read_delivery_document", {"window":window, "document_id":str(first.pk)}, "read"),
                           call("preview_scheduled_report", {"report":spec}, "preview")])
        def extract(prompt, data):
            body = data["document"]
            return {"rows":[{"values":{"cost":int(body.split(": ")[1])}, "source_line":1}]}
        with patch("kb.agent._get_llm", return_value=model), patch("kb.report_documents.invoke", side_effect=extract):
            job = connector_agent.run(response.json()["job"]["id"])
            self.assertEqual(job.status, "ready", job.error or str(job.events))
            page = json.loads(model.messages[1][-1].content)
            self.assertEqual([row["id"] for row in page["documents"]], [str(first.pk)])
            self.assertNotIn("Maintenance costs: 30", str(page))
            self.assertEqual(json.loads(model.messages[2][-1].content)["text"], first.md_content)
            self.assertEqual(job.preview["preview"], [{"Total":30}])
            plan = self.approve(job)
            self.assertTrue(plan.document_based)
            self.assertFalse(plan.tracker.enabled)
            plan.tracker.set_enabled(False)
            plan.refresh_from_db()
            self.assertTrue(plan.enabled)
            second = report("Second.txt", "Maintenance costs: 12")
            with patch("kb.feed_reports.workbook", wraps=reports.workbook) as workbook:
                delivery = reports.run_due(plan.next_run_at)[0]
                self.assertEqual(delivery.status, "accepted", delivery.error)
                self.assertEqual(workbook.call_args.args[2], [{"Total":42}])
            self.assertEqual(set(delivery.tracker_scope["documents"]), {str(first.pk), str(second.pk)})
            self.assertTrue(visible(delivery.desktop_notice,self.owner))
            self.child.active_fields = ["public"]
            self.child.save(update_fields=["active_fields"])
            self.assertFalse(visible(delivery.desktop_notice,self.owner))
            with self.assertRaises(ValueError):
                report_documents.read(TrackerReportSource(plan),window,str(second.pk))

    def test_document_lookup_requires_a_window_and_paginates_before_reading(self):
        from kb import report_documents
        source = TrackerReportSource(self.plan())
        text = "文档正文" * 1600
        docs = [Document(kb=self.child, original_name=f"report{i}", description="summary", md_content=text,
                         status="completed") for i in range(21)]
        Document.objects.bulk_create(docs)
        for bad in ({}, {"mode":"all"}, {"mode":"days", "days":0}):
            with self.assertRaises(ValueError):
                report_documents.catalogue(source,bad)
        self.assertEqual(report_documents.period({"mode":"month", "month":"2024-02"}),
                         {"mode":"dates", "start":"2024-02-01", "end":"2024-02-29"})
        window = {"mode":"today"}
        first = report_documents.catalogue(source,window)
        second = report_documents.catalogue(source,window,page=first["next_page"])
        self.assertEqual((len(first["documents"]),len(second["documents"]),second["next_page"]), (20,1,None))
        pk=first["documents"][0]["id"]
        read=report_documents.read(source,window,pk)
        self.assertEqual(read["text"]+report_documents.read(source,window,pk,read["next_offset"])["text"],text)
        with self.assertRaises(ValueError):
            report_documents.read(source,{"mode":"last_month"},pk)

    def test_latest_document_is_selected_by_ingestion_after_matching_all_terms_on_every_run(self):
        from django.utils import timezone
        from kb import report_documents

        plan = self.plan()
        source = TrackerReportSource(plan)
        window = {'mode':'latest'}
        query = ['Facility A', 'inspection']
        def doc(name, description, age):
            item = Document.objects.create(kb=self.child,original_name=name,description=description,
                                           status='completed',md_content='Inspection result: '+name)
            Document.objects.filter(pk=item.pk).update(created_at=timezone.now()-timedelta(days=age))
            return item

        older = doc('inspection A1','Facility A',620)
        first = doc('Facility A2','inspection',500)
        doc('inspection B','Facility B',5)
        doc('Facility A map','drawing',2)
        self.assertEqual([row['id'] for row in report_documents.catalogue(source,window,query)['documents']], [str(first.pk)])
        self.assertEqual(report_documents.read(source,window,first.pk,query=query)['text'],first.md_content)
        with self.assertRaises(ValueError):
            report_documents.read(source,window,older.pk,query=query)

        rule = daily_spec(range=window,delivery={'kind':'desktop'},columns=[{'label':'Result','field':'Result'}],
                          documents={'fields':['Result'],'query':query,'instructions':'Extract the inspection result.'})
        created = self.post(plan.pk,prompt='Deliver only the newest Facility A inspection each day.')
        model = FakeModel([call('preview_scheduled_report',{'report':rule})])
        def extract(prompt, data):
            return {'rows':[{'values':{'Result':data['name']},'source_line':1}]}
        with patch('kb.agent._get_llm',return_value=model),patch('kb.report_documents.invoke',side_effect=extract):
            job = connector_agent.run(created.json()['job']['id'])
            self.assertEqual(job.status,'ready',job.error)
            self.assertEqual(job.preview['preview'],[{'Result':first.original_name}])
            approved = self.approve(job)
            newest = doc('inspection A3','Facility A',0)
            with patch('kb.feed_reports.workbook',wraps=reports.workbook) as workbook:
                sent = reports.run_due(approved.next_run_at)[0]
            self.assertEqual(sent.status,'accepted',sent.error)
            self.assertEqual(workbook.call_args.args[2],[{'Result':newest.original_name}])
            self.assertEqual(sent.tracker_scope['documents'],[str(newest.pk)])

    def test_ocr_table_rows_have_stable_references_for_document_extraction(self):
        from django.utils import timezone
        from kb import report_documents

        source = TrackerReportSource(self.plan())
        raw = r'<table><tr><td>Metric</td><td>Change</td></tr><tr><td>Current</td><td>\uparrow</td></tr></table>'
        Document.objects.create(kb=self.child,original_name='Meter',status='completed',md_content=raw)
        spec = {'range':{'mode':'latest'},'documents':{'query':'Meter','ids':[],'fields':['Flag'],'instructions':'Find changes.'}}
        def read_rows(reply):
            with patch('kb.report_documents.invoke',return_value={'rows':[reply]}) as model:
                rows = list(report_documents.records(source,spec,timezone.now(),ZONE,None))
                return rows,model.call_args.args[1]['document']
        rows, body = read_rows({'values':{'Flag':'↑'},'source_line':2})
        self.assertEqual(rows[0]['Flag'],'↑')
        self.assertEqual(body.splitlines(),['[1] Metric | Change',r'[2] Current | \uparrow'])
        for bad in (True,0,3):
            with self.subTest(line=bad),self.assertRaisesMessage(ValueError,'原文依据'):
                read_rows({'values':{'Flag':'↑'},'source_line':bad})
        with self.assertRaisesMessage(ValueError,'原文依据'):
            read_rows({'values':{'Flag':'↑'},'quote':'not in this document'})

    def test_long_document_evidence_keeps_late_passages_and_deduplicates_overlap(self):
        from kb import report_documents
        rule = {"fields":["amount"], "instructions":"Extract the total."}
        body = "x"*15998 + "TOTAL 12" + "y"*65000 + "TOTAL 34"
        def excerpts(prompt, data):
            return {"passages":[v for v in ("TOTAL 12","TOTAL 34") if v in data["document"]]}
        with patch("kb.report_documents.invoke", side_effect=excerpts):
            self.assertEqual(report_documents.evidence(body,rule), "TOTAL 12\n\nTOTAL 34")
        with patch("kb.report_documents.invoke",return_value={"passages":["unsupported"]}):
            with self.assertRaises(ValueError):
                report_documents.evidence(body,rule)

    def test_document_feed_extractions_keep_tracker_schema_when_empty(self):
        from kb.feeds import claim, execute
        from kb.pipeline import process_document
        from kb.tracker import run_extraction
        self.enterContext(override_settings(MEDIA_ROOT=Path(self.enterContext(tempfile.TemporaryDirectory()))))
        feed = KnowledgeFeed.objects.create(kb=self.kb, name="Contract feed", mode="push", created_by=self.owner,
                                           adapter_spec={"ingest_mode": "documents"})
        source = TrackerReportSource(self.plan())
        def collect(items, deleted=()):
            run, _ = claim(feed.pk, trigger="push", payload={"schema": "fos-rag-feed/v1", "items": items,
                                                            "deleted": list(deleted)})
            self.assertEqual(execute(run.pk).status, "completed")
        collect([{"id": "lease", "title": "Lease A", "content": "Expires in 2030"}])
        doc = feed.records.get().pending_document
        with patch("kb.tracker.run_extraction_async"), patch("kb.tracker._llm_invoke",
                                                             return_value='{"Contract":"A", "Expiry":"2030"}'):
            process_document(str(doc.pk))
            self.assertTrue(run_extraction(doc.pk))
        spec = daily_spec(columns=[{"field": "Expiry", "label": "Expiry"}],
                          trigger={"condition": {"field": "Expiry", "op": "eq", "value": "2030"}})
        approved = reports.normalize(spec, source)
        self.assertEqual(reports.table(source, approved)[1], [{"Expiry": "2030"}])
        collect([], deleted=["lease"])
        renewed = reports.normalize(approved, source)
        self.assertEqual(reports.table(source, renewed, allow_empty=True)[1], [])
        self.assertIn("Expiry", reports.available(source)["fields"])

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
        self.assertEqual(self.client.post(reverse("kb:tracker_delivery_delete", args=[self.kb.slug,plan.pk])).status_code,404)
        self.assertEqual(self.post(plan.pk, action="delete").status_code,404)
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

    def test_deleting_an_active_plan_removes_only_its_schedule_drafts_runs_and_downloads(self):
        from urllib.parse import urlsplit
        from kb.models import ConnectorEvent, DesktopReportNotice

        row = self.row("Lease", "2028-01-01")
        job = self.prepare(self.plan(), daily_spec(delivery={'kind':'desktop'}))
        plan = self.approve(job)
        other = self.plan()
        run = reports.run_due(plan.next_run_at)[0]
        self.assertEqual(run.status,'accepted',run.error)
        notice = run.desktop_notice
        link = urlsplit(reports.download_link(run,'https://reports.example.test')).path
        self.assertEqual(self.client.get(link).status_code,200)
        url = reverse("kb:tracker_delivery_delete", args=[self.kb.slug,plan.pk])
        self.assertEqual(self.client.get(url).status_code,405)
        self.assertRedirects(self.client.post(url),self.page)
        self.assertFalse(FeedReportPlan.objects.filter(pk=plan.pk).exists())
        self.assertFalse(ConnectorDraft.objects.filter(pk=job.pk).exists())
        self.assertFalse(ConnectorEvent.objects.filter(job_id=job.pk).exists())
        self.assertFalse(FeedReportDelivery.objects.filter(pk=run.pk).exists())
        self.assertFalse(DesktopReportNotice.objects.filter(pk=notice.pk).exists())
        self.assertEqual(self.client.get(link).status_code,404)
        self.assertEqual(self.client.get(self.page,{'plan':plan.pk}).status_code,404)
        self.assertEqual(self.client.get(self.page).context['tracker_plan'].pk,other.pk)
        self.assertEqual(self.post(plan.pk,action='settings',existing_plan=True).status_code,404)
        self.assertEqual(self.post(plan.pk,prompt='Continue',existing_plan=True).status_code,404)
        self.assertEqual(reports.run_due(plan.next_run_at+timedelta(days=1)),[])
        row.refresh_from_db()
        self.assertTrue(Document.objects.filter(pk=row.document_id).exists())

    def test_deleting_during_preparation_cancels_the_run_and_allows_the_scheduler_to_continue(self):
        from kb.models import DesktopReportNotice

        self.row("Lease", "2028-01-01")
        job = self.prepare(self.plan(),daily_spec(delivery={'kind':'desktop'}))
        plan = self.approve(job)
        second_job = self.prepare(self.plan(),daily_spec(delivery={'kind':'desktop'}))
        second = self.approve(second_job)
        due = plan.next_run_at
        FeedReportPlan.objects.filter(pk=second.pk).update(next_run_at=due+timedelta(minutes=1))
        table = reports.table
        def delete_then_read(source,*args,**kwargs):
            if source.plan.pk == plan.pk:
                self.assertEqual(self.post(plan.pk,action='delete').status_code,200)
            return table(source,*args,**kwargs)
        with patch('kb.feed_reports.table',side_effect=delete_then_read),patch('kb.feed_reports.post_workflow') as external:
            sent = reports.run_due(due+timedelta(minutes=1))
            self.assertIsNone(reports.send(plan,spec=job.spec,request_key='deleted-plan-test'))
        self.assertEqual([(item.plan_id,item.status) for item in sent],[(second.pk,'accepted')])
        self.assertEqual(DesktopReportNotice.objects.count(),1)
        external.assert_not_called()

    def test_owner_can_delete_drafts_and_plans_with_tracker_off(self):
        plan = self.plan()
        self.tracker.set_enabled(False)
        foreign_url = reverse('kb:tracker_delivery_delete',args=[self.child.slug,plan.pk])
        self.assertEqual(self.client.post(foreign_url).status_code,404)
        self.assertEqual(self.post(plan.pk,action='delete').status_code,200)
        self.assertEqual(self.post(plan.pk,action='delete').status_code,404)
        self.assertIsNone(self.client.get(self.page).context['tracker_plan'])
        self.assertTrue(KbTracker.objects.filter(pk=self.tracker.pk).exists())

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

    def test_natural_language_digest_tool_previews_in_one_call(self):
        from kb.tests.test_report_digest import CONFIG
        self.row("Lease", "2027-04-01")
        plan = self.plan()
        job_id = self.post(plan.pk, prompt="每天检查，合同到期前三个月提醒。").json()["job"]["id"]
        condition = "在合同到期前三个自然月发送提醒。"
        report = daily_spec(columns=[{"field": name, "label": name} for name in ("Contract", "Expiry")],
                            trigger={"notify": "every_match"})
        model = FakeModel([call("preview_triggered_report", {"report": report, "condition": condition})])
        reason = "今天没有到达提醒日期的合同。"
        with patch("kb.agent._get_llm", return_value=model), patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                patch("kb.report_digest._call_digest_model", return_value=json.dumps({"send": False, "reason": reason})) as judge, \
                patch("kb.feed_reports.post_workflow") as mail:
            job = connector_agent.run(job_id)
        self.assertEqual(job.status, "ready", job.error or str(job.events))
        self.assertEqual(len(model.messages), 1)
        schema = model.tools["preview_triggered_report"]["function"]["parameters"]
        self.assertIn("condition", schema["required"])
        self.assertEqual(set(schema["properties"]), {"report", "condition"})
        self.assertTrue({"columns", "range", "schedule"} <= set(schema["properties"]["report"]["required"]))
        self.assertEqual(job.spec["trigger"]["condition"], {"digest": condition})
        self.assertFalse(job.preview["trigger_evaluation"]["matched"])
        self.assertEqual(job.preview["trigger_evaluation"]["explanation"], reason)
        judge.assert_called_once()
        mail.assert_not_called()
        self.assertFalse(plan.deliveries.exists())
        plan.refresh_from_db()
        self.assertFalse(plan.enabled)

    def test_digest_preview_accepts_a_send_condition_and_preserves_the_approved_rule(self):
        from kb.tests.test_report_digest import CONFIG
        rule = "Send only when a contract needs a renewal review."
        self.row("Lease", "2027-04-01")
        for tool, args in (("preview_engenie_digest", {"digest": {"send_condition": rule}}),
                           ("preview_triggered_report", {"report": daily_spec(), "digest": {"condition": rule}})):
            with self.subTest(tool=tool):
                plan = self.plan()
                previous = reports.normalize(daily_spec(trigger={
                    "condition": {"field": "Contract", "op": "contains", "value": "Lease"},
                    "match": "all", "notify": "on_enter", "cooldown_minutes": 120,
                }), TrackerReportSource(plan))
                plan.spec = previous
                plan.save(update_fields=["spec"])
                job_id = self.post(plan.pk, prompt=rule).json()["job"]["id"]
                model = FakeModel([call(tool, args)])
                with (patch("kb.agent._get_llm", return_value=model),
                      patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG),
                      patch("kb.report_digest._call_digest_model", return_value='{"send":false,"reason":"No renewals due."}'),
                      patch("kb.feed_reports.post_workflow") as mail):
                    job = connector_agent.run(job_id)
                self.assertEqual(job.status, "ready", job.error or str(job.events))
                self.assertEqual(job.spec["trigger"]["condition"], {"digest": rule})
                if tool == "preview_engenie_digest":
                    self.assertEqual(job.spec["trigger"]["cooldown_minutes"], 120)
                    self.assertIn("send_condition", model.tools[tool]["function"]["parameters"]["properties"]["digest"]["properties"])
                plan.refresh_from_db()
                self.assertEqual(plan.spec, previous)
                mail.assert_not_called()

    def test_explicit_digest_and_structured_rules_keep_their_meaning(self):
        from kb.report_conditions import MissingDeliveryCondition, conditional_preview_report
        source = TrackerReportSource(self.plan())
        rule = "Notify if any contract expires in three months."
        for params in ({"condition": rule}, {"digest_condition": rule}, {"trigger": {"digest": rule}},
                       {"trigger": {"condition": rule}}, {"trigger": {"condition": {"digest": rule}}},
                       {"trigger": {"type": "digest", "instructions": rule}}, {"send_condition": rule},
                       {"digest": {"send_condition": rule}}, {"digest": {"enabled": True, "condition": rule}}):
            with self.subTest(params=params):
                spec = reports.normalize(daily_spec(**params), source)
                self.assertEqual(spec["trigger"]["condition"], {"digest": rule})
        field = {"field": "Contract", "op": "contains", "value": "Lease"}
        self.assertEqual(reports.normalize(conditional_preview_report(daily_spec(), condition=field), source)["trigger"]["condition"], field)
        with self.assertRaisesRegex(ValueError, "不一致"):
            conditional_preview_report(daily_spec(trigger={"condition": field}), condition=rule)
        for value in (daily_spec(digest={"enabled": True, "instructions": rule}), daily_spec(trigger={"notify":"on_enter"})):
            with self.assertRaises(MissingDeliveryCondition):
                conditional_preview_report(value)

    def test_current_plan_and_paginated_runs_are_independent_of_chat(self):
        from kb.tracker_delivery_views import RUNS_PER_PAGE
        source = TrackerReportSource(self.plan())
        plan = source.plan
        spec = reports.normalize(daily_spec(trigger={"condition": {"digest": "Check the expiration."}}), source)
        plan.spec = spec
        plan.enabled = True
        plan.schedule_mode, plan.cron, plan.timezone = "cron", "0 9 * * *", "Asia/Shanghai"
        plan.save()
        draft = self.plan()  # A more recently touched settings-only draft.
        scope = {"libraries":[str(self.kb.pk)], "fields":["Contract"]}
        for i in range(RUNS_PER_PAGE + 2):
            plan.deliveries.create(request_key="test:fixture:" + str(i), status="skipped", error="condition_not_met",
                                   tracker_scope=scope, digest={"decision": {"reason": "Check " + str(i)}},
                                   html_content=b"PRIVATE_ATTACHMENT")
        plan.deliveries.create(request_key="preview", status="preview")
        foreign = draft.deliveries.create(request_key="test:foreign", status="accepted")
        response = self.client.get(self.page)
        self.assertEqual(response.context["tracker_plan"].pk, plan.pk)
        self.assertIsNone(response.context["tracker_thread"])
        self.assertContains(response, "当前计划")
        self.assertContains(response, "运行历史")
        self.assertEqual(response.context["tracker_overview"]["trigger"]["condition"], {"digest":"Check the expiration."})
        self.assertEqual(response.context["tracker_overview"]["fields"], ["Contract"])
        activity = reverse("kb:tracker_delivery_activity", args=[self.kb.slug, plan.pk])
        first = self.client.get(activity).json()["runs"]
        self.assertEqual(len(first["items"]), RUNS_PER_PAGE)
        self.assertEqual(first["items"][0]["origin"], "test")
        self.assertEqual(first["items"][0]["reason"], "Check " + str(RUNS_PER_PAGE+1))
        plan.deliveries.create(request_key="test:newer", status="pending")
        older = self.client.get(activity, {"before":first["next"]}).json()["runs"]
        self.assertEqual(len(older["items"]), 2)
        self.assertIsNone(older["next"])
        ids = {item["id"] for item in first["items"] + older["items"]}
        self.assertEqual(len(ids), RUNS_PER_PAGE+2)
        self.assertNotIn(str(foreign.pk), ids)
        self.assertNotIn("PRIVATE_ATTACHMENT", response.content.decode())
        self.assertNotIn(WORKFLOW, response.content.decode())
        self.assertEqual(self.client.get(activity, {"before": str(foreign.pk)}).status_code, 404)
        self.assertEqual(self.client.get(activity, {"before": "invalid"}).status_code, 404)
        self.assertEqual(self.client.get(self.page, {"plan": draft.pk}).context["tracker_overview"]["phase"], "draft")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(activity).status_code, 404)

    def test_history_withholds_reasons_when_an_original_source_becomes_private(self):
        plan = self.plan()
        scope = {"libraries": [str(self.child.pk)], "fields": ["Contract"]}
        plan.deliveries.create(request_key="test:scope", status="failed", error="RESTRICTED_ERROR", tracker_scope=scope,
                               digest={"decision":{"reason":"RESTRICTED_DECISION"}})
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        self.kb.visibility = "shared"
        self.kb.save(update_fields=["visibility", "updated_at"])
        KnowledgeBase.objects.filter(pk=self.child.pk).update(visibility="individual", created_by=self.other)
        url = reverse("kb:tracker_delivery_activity", args=[self.kb.slug, plan.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        item, = response.json()["runs"]["items"]
        self.assertTrue(item["restricted"])
        self.assertEqual(item["status"], "failed")
        self.assertNotIn("RESTRICTED_", response.content.decode())

    def test_missing_condition_returns_a_specific_repair_without_making_an_unconditional_plan(self):
        self.row("Lease", "2027-04-01")
        plan = self.plan()
        job_id = self.post(plan.pk, prompt="Send only when at least one contract is present.").json()["job"]["id"]
        report = daily_spec(digest={"enabled":False})
        args = {"report":report}
        repaired = {**args, "condition":{"metric":"row_count", "op":"gte", "value":1}}
        model = FakeModel([call("preview_triggered_report", args),
                           call("preview_triggered_report", repaired, identity="corrected")])
        with patch("kb.agent._get_llm", return_value=model), patch("kb.feed_reports.post_workflow") as mail:
            job = connector_agent.run(job_id)
        self.assertEqual(job.status, "ready", job.error)
        error = json.loads(model.messages[1][-1].content)
        self.assertEqual(error["missing_fields"], ["condition"])
        self.assertIn("condition", error["correction"])
        self.assertEqual(job.spec["trigger"]["condition"], repaired["condition"])
        self.assertTrue(job.preview["trigger_evaluation"]["matched"])
        self.assertFalse(plan.deliveries.exists())
        mail.assert_not_called()
