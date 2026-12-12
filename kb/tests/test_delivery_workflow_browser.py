"""Exercise account workflow reuse in the two editors without calling Microsoft."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb import feed_reports
from kb.browser_runtime import launch_options
from kb.models import FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed
from kb.report_sources import TrackerReportSource


def workflow(name):
    return f"https://tenant.environment.api.powerplatform.com/workflows/{name}/triggers/manual/paths/invoke?sig=fixture-{name}"


@override_settings(FEED_REPORT_PUBLIC_BASE="https://reports.example.test")
class DeliveryWorkflowBrowserTests(StaticLiveServerTestCase):
    def test_account_destinations_and_task_overrides_remain_independent(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media"))
        user = get_user_model().objects.create_user("delivery-owner", is_staff=True)
        self.client.force_login(user)
        kb = KnowledgeBase.objects.create(name="Orders", slug="orders", is_folder=True,
                                          visibility="individual", created_by=user)
        feed = KnowledgeFeed.objects.create(kb=kb, name=kb.name, mode="push", created_by=user)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{"label": "Order"}])
        plan = FeedReportPlan.objects.create(tracker=tracker, created_by=user)
        # Existing links must not be silently replaced by new account defaults.
        for source in (feed, TrackerReportSource(plan)):
            feed_reports.save_workflow_settings(user, source, {
                "email_workflow_url": workflow("task-mail"), "teams_workflow_url": workflow("task-teams"),
                "html_attachments_supported": True,
            })

        profile = self.live_server_url + reverse("accounts:profile") + "#teams-workflows"
        tracker_url = self.live_server_url + TrackerReportSource(plan).settings_url
        feed_url = self.live_server_url + reverse("kb:feeds", query={"kb": kb.slug, "edit": feed.pk})
        editors = [
            ("tracker", tracker_url, reverse("kb:tracker_delivery_action", args=[kb.slug, plan.pk]), "chat"),
            ("feed", feed_url, reverse("kb:feed_action"), "channel"),
        ]
        errors = []
        with sync_playwright() as playwright, patch("kb.feed_reports.post_workflow") as post:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.context.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(self.live_server_url + "/") else route.abort())
                page.set_default_timeout(7000)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(tracker_url)
                personal_email = page.locator('#trackerEmailSource option[value="email"]')
                expect(personal_email).to_be_disabled()
                page.locator("#trackerEmailWorkflow").fill(workflow("unsaved"))
                with page.context.expect_page() as opened:
                    page.locator('#trackerDeliveryForm a[href$="#teams-workflows"]').click()
                account = opened.value
                expect(account).to_have_url(profile)
                form = account.locator("#teams-workflows")
                for target in ("email", "chat", "channel"):
                    form.locator(f'[name="{target}_workflow_url"]').fill(workflow(target))
                form.locator('button[type="submit"]').click()
                for target in ("email", "chat", "channel"):
                    expect(form.locator(f'[name="remove_{target}"]')).to_be_visible()
                    expect(form.locator(f'[name="{target}_workflow_url"]')).to_have_value("")
                self.assertNotIn("sig=fixture-", account.content())
                self.assertTrue(account.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))

                # Recreate a switch back to the editor even when headless Chrome keeps both tabs visible.
                page.bring_to_front()
                page.evaluate("window.dispatchEvent(new Event('focus'))")
                expect(personal_email).to_be_enabled()
                expect(page.locator("#trackerEmailWorkflow")).to_have_value(workflow("unsaved"))
                for name, url, action, target in editors:
                    if name == "feed":
                        page.goto(url)
                    self._switch(page, name, action, target, use_account=True)
                    page.reload()
                    expect(page.locator(f"#{name}EmailSource")).to_have_value("email")
                    expect(page.locator(f"#{name}TeamsSource")).to_have_value(target)
                    expect(page.locator(f"#{name}EmailWorkflow")).to_be_hidden()
                    self.assertNotIn("sig=fixture-", page.content())

                # A removed account destination must stay selected until explicitly changed.
                account.bring_to_front()
                form.locator("[name=remove_email]").check()
                form.locator('button[type="submit"]').click()
                expect(form.locator("[name=remove_email]")).to_have_count(0)
                expect(form.locator("[name=remove_chat]")).to_be_visible()
                account.close()
                page.set_viewport_size({"width": 1280, "height": 850})
                for name, url, action, target in editors:
                    page.goto(url)
                    self._switch(page, name, action, target, use_account=False)
                    page.reload()
                    expect(page.locator(f"#{name}EmailSource")).to_have_value("task")
                    expect(page.locator(f"#{name}TeamsSource")).to_have_value("task")
                    expect(page.locator(f"#{name}EmailWorkflow")).to_have_value("")
                self.assertFalse(errors, errors)
                post.assert_not_called()
            finally:
                browser.close()

        for saved in (FeedReportPlan.objects.get(pk=plan.pk), FeedReportPlan.objects.get(feed=feed)):
            config = feed_reports.destination(saved)
            self.assertEqual(feed_reports.workflow_bindings(config),
                             {"email": workflow("task-mail"), "teams": workflow("task-teams")})
            self.assertTrue(config["html_attachments_supported"])

    def _switch(self, page, name, action, target, *, use_account):
        tracker = name == "tracker"
        email = page.locator(f"#{name}EmailSource")
        teams = page.locator(f"#{name}TeamsSource")
        support = page.locator("#trackerHtmlSupport" if tracker else "#feedHtmlAttachmentsSupported")
        expect(email).to_be_visible()
        expect(email).to_have_value("task" if use_account else "email")
        expect(teams).to_have_value("task" if use_account else target)
        expect(teams.locator('option[value="email"]')).to_have_count(0)
        email.select_option("email" if use_account else "task")
        teams.select_option(target if use_account else "task")
        for suffix in ("EmailWorkflow", "TeamsWorkflow"):
            field = page.locator(f"#{name}{suffix}")
            if use_account:
                expect(field).to_be_hidden()
            else:
                expect(field).to_be_visible()
                expect(field).to_have_value("")
        if use_account:
            expect(support).to_be_hidden()
        else:
            expect(support).to_be_checked()
        with page.expect_response(self.live_server_url + action) as saved:
            page.locator('#trackerDeliveryForm button[type="submit"]' if tracker else "#feedSave").click()
        response = saved.value
        self.assertNotIn("sig=fixture-", response.request.post_data)
        self.assertEqual(response.status, 200, response.text())
        self.assertNotIn("sig=fixture-", response.text())
        result = response.json()
        state = result["report"] if tracker else result["feed"]["workflow_settings"]
        self.assertEqual(state["email_workflow_source"], "email" if use_account else "task")
        self.assertEqual(state["html_attachments_supported"], not use_account)
        self.assertTrue(state["task_html_attachments_supported"])
        if tracker:
            expect(page.locator("#trackerDeliveryMessage")).not_to_be_empty()
        else:
            expect(page.locator("#feedEditor")).to_be_hidden()
