from __future__ import annotations

import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb import connector_agent
from kb.browser_runtime import launch_options
from kb.models import FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed
from kb.tracker_delivery_views import RUNS_PER_PAGE
from kb.tests.test_connector import FakeModel, call
from kb.tests.test_report_digest import CONFIG
from kb.tests.test_tracker_delivery import WORKFLOW, daily_spec


@override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
class TrackerDeliveryBrowserTests(StaticLiveServerTestCase):
    def test_cross_library_plan_from_digest_to_result_tracker_on_mobile(self):
        owner = get_user_model().objects.create_user("digest-analyst")
        for index, name in enumerate(("每日收入", "每日支出")):
            kb = KnowledgeBase.objects.create(name=name, slug=f"ledger-{index}", created_by=owner, visibility="individual")
            tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "金额"}, {"label": "编号"}])
            tracker.rows.create(status="done", values={"金额": 20 - index * 3, "编号": "P01"})
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page = context.new_page()
                page.goto(self.live_server_url + reverse("kb:digest_start"))
                page.get_by_role("link", name="跨库分析追踪表").click()
                page.get_by_label("每日收入").check()
                page.get_by_label("每日支出").check()
                page.get_by_role("button", name="手动编辑方案").click()
                page.get_by_label("结果知识库名称").fill("经营日报")
                page.get_by_label("结果列（用逗号分隔）").fill("净收入")
                page.get_by_label("分析要求", exact=True).fill("计算总收入与总支出的差额。")
                page.locator(".dg-source-options > summary").click()
                page.get_by_label("哪些结果列不能为空").fill("净收入")
                for name, driver in [("每日收入", True), ("每日支出", False)]:
                    panel = page.locator(".dg-source-rule").filter(has_text=name)
                    panel.locator("summary").click()
                    panel.locator("[data-rule=window]").select_option("added" if driver else "all")
                    panel.locator("[data-rule=join_key]").fill("编号")
                    if driver:
                        panel.locator("[data-rule=driver]").check()
                    panel.locator("[data-picker]").select_option("金额")
                    expect(panel.locator("[data-rule=columns]")).to_have_value("金额")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.get_by_role("button", name="保存为待确认方案").click()
                expect(page.locator("#dgReviewActions")).to_be_visible()
                page.get_by_role("button", name="手动编辑方案").click()
                expect(page.locator(".dg-source-rule [data-rule=driver]:checked")).to_have_count(1)
                expect(page.get_by_label("哪些结果列不能为空")).to_have_value("净收入")
                page.get_by_role("button", name="返回设计对话").click()
                page.get_by_role("button", name="确认创建并启用").click()
                expect(page.get_by_role("heading", name="经营日报")).to_be_visible()
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                page.get_by_role("button", name="立即运行一次").click()
                expect(page.get_by_text("已排队", exact=True)).to_be_visible()
                def run_scheduler():
                    from kb.feed_reports import run_due
                    try:
                        return [r.status for r in run_due()]
                    finally:
                        connections.close_all()
                with (patch("kb.digest_libraries.infer_digest", return_value=('{"rows":[{"净收入":3}]}', "fixture")),
                      ThreadPoolExecutor(max_workers=1) as worker):
                    self.assertEqual(worker.submit(run_scheduler).result(timeout=20), ["accepted"])
                expect(page.get_by_text("已写入", exact=True)).to_be_visible(timeout=12000)
                page.get_by_role("link", name="打开结果追踪表").click()
                expect(page.locator('td[title="净收入：3"]')).to_be_visible()
                page.get_by_role("link", name="跨库分析计划").click()
                page.get_by_role("link", name="查看来源关系").click()
                self.assertIn("/graph/?focus=digest-", page.url)
            finally:
                browser.close()

    def test_open_existing_task_digest_from_an_unbound_chat(self):
        owner = get_user_model().objects.create_user("feed-editor")
        kb = KnowledgeBase.objects.create(name="设备记录", slug="digest-feed", created_by=owner,
                                         visibility="individual", is_folder=True)
        feed = KnowledgeFeed.objects.create(kb=kb, created_by=owner, mode="push")
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width": 390, "height": 844})
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page = context.new_page()
                page.goto(self.live_server_url + reverse("kb:connector_builder"))
                expect(page.locator("#reportMode")).to_be_hidden()
                page.locator("#connectorPrompt").fill("未发送的采集需求")
                with context.expect_page() as opened:
                    page.locator("#digestSourceLink").click()
                report = opened.value
                expect(report.locator("#connectorPage")).to_have_attribute("data-feed-id", str(feed.pk))
                option = report.get_by_role("radio", name="EnGenie Digest")
                expect(option).to_be_checked()
                expect(option).to_be_enabled()
                expect(report.locator("#digestSourceLink")).to_be_hidden()
                report.locator("#connectorPrompt").fill("请汇总本周的异常")
                report.get_by_role("radio", name="自动", exact=True).check()
                expect(report.locator("#connectorPrompt")).to_have_value("请汇总本周的异常")
                report.reload()
                expect(report.get_by_role("radio", name="自动", exact=True)).to_be_checked()
                expect(page.locator("#connectorPrompt")).to_have_value("未发送的采集需求")
            finally:
                browser.close()
        self.assertFalse(FeedReportPlan.objects.filter(spec__kind="report").exists())

    def test_open_tracker_save_settings_review_digest_and_pause_on_mobile(self):
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)):
            owner = get_user_model().objects.create_user("mobile-owner")
            kb = KnowledgeBase.objects.create(name="合同台账", slug="contracts", created_by=owner,
                                             visibility="individual", is_folder=True)
            tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "Contract"}])
            tracker.rows.create(status="done", values={"Contract": "Lease 42"})
            self.client.force_login(owner)
            session = self.client.cookies[settings.SESSION_COOKIE_NAME].value
            spec = daily_spec()
            reply = json.dumps({"send": True, "reason": "Lease 42 qualifies.", "summary": "Review Lease 42."})
            skipped = json.dumps({"send": False, "reason": "No contract is due at this check."})
            with sync_playwright() as playwright, \
                    patch("kb.collector_api.start_async", side_effect=connector_agent.run), \
                    patch("kb.agent._get_llm", return_value=FakeModel([call("preview_triggered_report", {"report": spec, "condition": "Only send for Lease 42."})])), \
                    patch("fos_rag.isolated_model.read_model_config", return_value=CONFIG), \
                    patch("kb.report_digest._call_digest_model", side_effect=[reply, skipped]), \
                    patch("kb.feed_reports.post_workflow") as mail:
                browser = playwright.chromium.launch(**launch_options())
                try:
                    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                    context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": session, "url": self.live_server_url}])
                    page = context.new_page()
                    page.set_default_timeout(7000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1, "scope_kb": kb.slug}))
                    page.locator("#input").fill("稍后继续这个问题")
                    page.locator("#chatTasks").click()
                    chat_link = page.get_by_role("link", name="EnGenie Digest")
                    expect(chat_link).to_have_attribute("href", self.live_server_url + reverse("kb:digest_start", query={"kb": kb.slug}))
                    chat_link.click()
                    digest_page = page.frame_locator("#chatTaskFrame iframe")
                    expect(digest_page.get_by_role("radio", name="EnGenie Digest")).to_be_checked()
                    self.assertEqual(len(context.pages), 1)
                    page.locator("#chatTaskBack").click()
                    expect(page.locator("#input")).to_have_value("稍后继续这个问题")
                    page.goto(self.live_server_url + reverse("kb:manage_detail", args=[kb.slug]))
                    page.locator("#trackerDeliveryEntry").click()
                    expect(page.locator("#reviewDeliveryPreview")).to_be_hidden()
                    page.locator("#deliverySettings summary").click()
                    page.locator("#trackerEmailWorkflow").fill(WORKFLOW)
                    page.locator("#trackerDeliveryForm button").click()
                    expect(page.locator('[data-workflow-state="email"]')).to_have_text("已保存")
                    plan_id = parse_qs(urlsplit(page.url).query)['plan'][0]
                    self.assertNotIn(WORKFLOW, page.content())
                    page.locator("#deliverySettings summary").click()
                    page.locator(".cx-prompt").last.click()
                    draft_text = page.locator("#connectorPrompt").input_value()
                    self.assertIn("合同", draft_text)
                    expect(page.get_by_role("radio", name="自动", exact=True)).to_be_checked()
                    page.get_by_role("radio", name="EnGenie Digest").check()
                    expect(page.locator("#connectorPrompt")).to_have_value(draft_text)
                    page.locator("#connectorSend").click()
                    expect(page.locator(".cx-preview")).to_contain_text("Lease 42 qualifies.", timeout=15000)
                    expect(page.locator("#trackerPlanPhase")).to_have_text("待确认")
                    expect(page.locator("#trackerPlanDefinition")).to_contain_text("Only send for Lease 42.")
                    expect(page.locator("#trackerPlanDefinition")).to_contain_text("EnGenie Digest")
                    expect(page.locator("#trackerRunsEmpty")).to_be_visible()
                    review = page.get_by_role("button", name="查看预览并确认")
                    expect(review).to_be_visible()
                    page.reload()
                    expect(review).to_be_visible()
                    review.click()
                    expect(page.locator("[data-cx-enable]")).to_be_focused()
                    expect(page.locator("#trackerPlanPhase")).to_have_text("待确认")
                    page.locator("[data-cx-enable]").click()
                    expect(page.locator("#trackerDeliveryToggle")).to_have_text("暂停投递")
                    expect(review).to_be_hidden()
                    expect(page.locator("#trackerPlanDefinition")).to_contain_text("09:00")
                    expect(page.locator("#trackerPlanDefinition")).to_contain_text("owner@example.test")
                    page.locator("[data-report-test]").click()
                    history = page.locator("#trackerRunsList")
                    expect(history).to_contain_text("本次检查已跳过")
                    expect(history).to_contain_text("No contract is due at this check.")
                    page.locator("#trackerDeliveryToggle").click()
                    expect(page.locator("#trackerDeliveryStatus")).to_contain_text("已暂停")
                    page.reload()
                    expect(page.get_by_role("radio", name="EnGenie Digest")).to_be_checked()
                    page.get_by_role("radio", name="自动", exact=True).check()
                    expect(page.locator("#trackerPlanDefinition")).to_contain_text("EnGenie Digest")
                    expect(page.locator("#trackerRunsList")).to_contain_text("测试发送")
                    expect(page.locator(".cx-preview")).to_contain_text("Only send for Lease 42.")
                    expect(page.locator("#trackerDeliveryToggle")).to_have_text("恢复投递")
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                    page.set_viewport_size({"width": 1280, "height": 900})
                    page.locator("#connectorNew").click()
                    expect(page.locator("#connectorWelcome")).to_be_visible()
                    expect(page.locator("#trackerDeliveryToggle")).to_be_hidden()
                    expect(page.locator("#trackerPlanDelete button")).to_be_hidden()
                    page.locator("#trackerPlanSelect").select_option(plan_id)
                    expect(page.locator(".cx-preview")).to_contain_text("Lease 42 qualifies.")
                    self.assertFalse(errors, errors)
                    mail.assert_not_called()
                finally:
                    browser.close()
            self.assertEqual(FeedReportPlan.objects.count(), 1)
            self.assertTrue(FeedReportPlan.objects.get(pk=plan_id).tracker_drafts.latest("created_at").digest_requested)
            self.assertFalse(KnowledgeFeed.objects.exists())

    def test_saved_plans_history_and_pagination_without_a_conversation(self):
        owner = get_user_model().objects.create_user("plan-owner")
        kb = KnowledgeBase.objects.create(name="合同库", slug="plan-history", created_by=owner,
                                         visibility="individual", is_folder=True)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label":"Contract"}])
        plan = FeedReportPlan.objects.create(tracker=tracker, created_by=owner, enabled=True, schedule_mode="cron",
                                             cron="0 9 * * *", spec=daily_spec(kind="report", title="合同周报"))
        draft = FeedReportPlan.objects.create(tracker=tracker, created_by=owner)
        self.assertFalse(plan.tracker_drafts.exists())
        scope = {"libraries":[str(kb.pk)], "fields":["Contract"]}
        plan.deliveries.create(request_key="oldest", status="failed", error="记录读取失败", tracker_scope=scope)
        for i in range(RUNS_PER_PAGE):
            plan.deliveries.create(request_key="test:" + str(i), status="accepted", tracker_scope=scope)
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
                context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie, "url": self.live_server_url}])
                page = context.new_page()
                page.goto(self.live_server_url + reverse("kb:tracker_delivery", args=[kb.slug]))
                expect(page.locator("#trackerPlanSelect")).to_have_value(str(plan.pk))
                expect(page.locator("#trackerPlanDefinition")).to_contain_text("合同周报")
                expect(page.locator("#trackerRunsList li")).to_have_count(RUNS_PER_PAGE)
                page.locator("#trackerRunsMore").click()
                expect(page.locator("#trackerRunsList li")).to_have_count(RUNS_PER_PAGE+1)
                expect(page.locator("#trackerRunsList li").last).to_contain_text("记录读取失败")
                page.locator("#trackerRunsRefresh").click()
                expect(page.locator("#trackerRunsList li")).to_have_count(RUNS_PER_PAGE)
                page.evaluate("FOSI18n.setLanguage('en', false)")
                expect(page.locator("#trackerHistoryHeading")).to_have_text("Run history")
                expect(page.locator("#trackerRunsList li").first).to_contain_text("Test send")
                page.locator("#trackerPlanSelect").select_option(str(draft.pk))
                expect(page.locator("#trackerRunsEmpty")).to_be_visible()
                expect(page.locator("#trackerRunsList li")).to_have_count(0)
                expect(page.locator("#trackerDeliveryToggle")).not_to_be_visible()
                page.goto(self.live_server_url + reverse("kb:tracker", args=[kb.slug]))
                page.locator(".tracker-manage summary").click()
                page.locator("#trkDisable").click()
                expect(page.locator("#trkEnable")).to_be_visible()
                page.get_by_role("link", name="Delivery plans", exact=True).or_(
                    page.locator("a[href$='/tracker/delivery/']")).first.click()
                expect(page.locator("#composerForm")).to_have_count(0)
                page.locator("#trackerPlanSelect").select_option(str(plan.pk))
                expect(page.locator("#trackerPlanDefinition")).to_contain_text("合同周报")
                page.locator("#trackerRunsMore").click()
                expect(page.locator("#trackerRunsList li")).to_have_count(RUNS_PER_PAGE+1)
                expect(page.locator("#trackerDeliveryToggle")).to_have_count(0)
                page.set_viewport_size({"width":390,"height":844})
                remove = page.locator("#trackerPlanDelete button")
                confirm = page.locator("dialog[open]")
                remove.click()
                expect(confirm).to_contain_text("合同周报")
                page.keyboard.press("Escape")
                expect(page.locator("#trackerPlanSelect")).to_have_value(str(plan.pk))
                remove.click()
                confirm.locator('button[value="ok"]').click()
                expect(page.locator("#trackerPlanSelect")).to_have_value(str(draft.pk))
                expect(page.locator(f'#trackerPlanSelect option[value="{plan.pk}"]')).to_have_count(0)
                remove.click()
                confirm.locator('button[value="ok"]').click()
                expect(page.locator("#trackerPlanSelect")).to_have_value("")
                expect(remove).to_be_hidden()
                page.reload()
                expect(page.locator("#trackerRunsEmpty")).to_be_hidden()
                expect(page.locator("#trackerPlanSelect")).to_be_hidden()
                expect(page.locator("#connectorNew")).to_be_hidden()
                expect(remove).to_be_hidden()
            finally:
                browser.close()
