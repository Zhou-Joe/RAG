"""The same automation center can open chat and manage a task on a narrow screen."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import FeedReportDelivery, FeedReportPlan, FeedRun, KbTracker, KnowledgeBase, KnowledgeFeed


class TaskCenterBrowserTests(StaticLiveServerTestCase):
    def test_filters_run_visibility_and_pause(self):
        owner = get_user_model().objects.create_user('task-browser-owner', is_staff=True)
        library = KnowledgeBase.objects.create(name='Readings ' * 10, slug='reports', is_folder=True, created_by=owner)
        feed = KnowledgeFeed.objects.create(kb=library, name=library.name, created_by=owner, mode='push')
        FeedRun.objects.create(feed=feed, status='completed')
        tracker = KbTracker.objects.create(kb=library, enabled=False)
        document_plan = FeedReportPlan.objects.create(tracker=tracker, created_by=owner, document_based=True)
        # The run status is public to its owner, but no unverified source or error detail may be shown.
        FeedReportDelivery.objects.create(plan=document_plan, status='failed', request_key='run', error='private failure')
        self.client.force_login(owner)
        session = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={'width': 390, 'height': 844}, reduced_motion='reduce')
                context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'value': session, 'url': self.live_server_url}])
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(self.live_server_url + reverse('kb:feeds'))
                expect(page.locator('.task-row')).to_have_count(2)
                page.locator('#newTaskMenu summary').click()
                # A clipped popover can report "visible" even when it is behind the page header.
                self.assertTrue(page.locator('#newTaskMenu a').last.evaluate("""a => {
                    const rect = a.getBoundingClientRect();
                    return a.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
                }"""))
                page.keyboard.press('Escape')
                page.locator('#taskStatus').select_option('failed')
                expect(page.locator('.task-row')).to_have_count(1)
                page.locator('[data-category="delivery"] .task-toggle').click()
                expect(page.locator('.task-history')).to_contain_text('记录不可用')
                expect(page.locator('.task-history')).not_to_contain_text('private failure')
                identifier = '#' + document_plan.pk.hex[:8]
                expect(page.locator('.task-title')).to_contain_text(identifier)
                page.locator('button[data-action="delete"]').click()
                expect(page.locator('dialog[open] .dialog-msg')).to_contain_text(identifier)
                page.keyboard.press('Escape')
                page.locator('#taskStatus').select_option('')
                page.locator('.task-tabs [data-kind="collection"]').click()
                page.locator('.task-toggle').click()
                expect(page.locator('.task-history')).to_contain_text('已完成')
                page.locator('button[data-action="pause"]').click()
                expect(page.locator('.task-state')).to_contain_text('已暂停')
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'))
                self.assertFalse(errors, errors)
            finally:
                browser.close()
        feed.refresh_from_db()
        self.assertFalse(feed.enabled)
