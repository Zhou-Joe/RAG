from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import (DigestDesignDraft, FeedReportDelivery, FeedReportPlan, KbTracker, KnowledgeBase,
                       TrackerRow, TrackerSheet)


class TrackerDigestNavigationTests(StaticLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user('tracker-browser')
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name='Records', slug='tracker-browser', visibility='individual',
                                               created_by=self.owner, is_folder=True)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': 'Reading'}])

    def open_page(self, path):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(**launch_options())
        self.addCleanup(browser.close)
        page = browser.new_page(reduced_motion='reduce')
        page.set_default_timeout(6000)
        page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                   'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
        page.goto(self.live_server_url + path)
        page.evaluate('window.originalPage = true')
        return page

    def test_tracker_menu_handles_parent_focus_before_a_pointer_click(self):
        path = reverse('kb:tracker', args=[self.kb.slug])
        page = self.open_page(path)
        # WebKit may focus the nearest focusable parent instead of a clicked
        # button or link. Reproduce its mousedown sequence in Chromium too.
        page.evaluate("""() => {
            document.querySelector('.tracker-manage > div').addEventListener('mousedown', event => {
                event.preventDefault();
                document.getElementById('pageContent').focus({preventScroll:true});
            });
        }""")
        menu = page.locator('.tracker-manage')
        trigger = menu.locator('summary')
        settings_button = page.locator('[data-tracker-settings]')
        trigger.click()
        settings_button.click()
        expect(menu.locator('div')).to_be_hidden()
        expect(page.locator('#trackerFields')).to_be_focused()
        fields = page.locator('[data-config-tab="fields"]')
        references = page.locator('[data-config-tab="references"]')
        views = page.locator('[data-config-tab="views"]')
        fields.press('ArrowLeft')
        expect(references).to_be_focused()
        expect(references).to_have_attribute('aria-selected', 'true')
        expect(page.locator('[data-ref-query]')).to_be_editable()
        references.press('ArrowLeft')
        expect(views).to_be_focused()
        page.locator('[data-new]').click()
        expect(page.locator('[data-editor] [data-instruction]')).to_be_focused()
        page.locator('[data-editor] [data-instruction]').press('Escape')
        expect(settings_button).to_be_focused()
        expect(page.locator('#trackerSettings')).to_be_hidden()
        settings_button.click()
        views.press('Home')
        expect(fields).to_be_focused()
        trigger.click()
        page.locator('#trackerFields').focus()
        expect(menu.locator('div')).to_be_hidden()
        trigger.click()
        trigger.press('Escape')
        expect(menu.locator('div')).to_be_hidden()
        expect(trigger).to_be_focused()
        trigger.click()
        menu.locator('#trkMonitorBtn').click()
        expect(page).to_have_url(self.live_server_url + reverse('kb:tracker_history', args=[self.kb.slug]))

    def test_tracker_filters_sort_and_paging_keep_the_editor_and_ignore_a_late_poll(self):
        TrackerRow.objects.bulk_create([
            TrackerRow(tracker=self.tracker, status='done', values={'Reading': f'{i:02}'}) for i in range(26)
        ])
        self.tracker.rows.create(status='failed', error='Missing source')
        page = self.open_page(reverse('kb:tracker', args=[self.kb.slug]) + '?per=25')
        page.locator('[data-tracker-settings]').click()
        page.locator('#trackerFields').fill('unsaved')
        # Simulate a poll whose response arrives even after the browser aborted it.
        page.evaluate("""() => {
            const fetch = window.fetch;
            window.fetch = (url, options) => {
                if (!new URL(url, location.href).searchParams.has('cursor')) return fetch(url, options);
                window.fetch = fetch;
                return new Promise(resolve => window.releasePoll = () => resolve(new Response('', {status:403})));
            };
            window.trackerLive.refresh();
        }""")
        page.wait_for_function('!!window.releasePoll')
        rows = page.locator('#trkRecords tr.trk-row')
        page.locator('[data-status-filter="done"]').click()
        expect(page.locator('[data-status-filter="done"]')).to_have_attribute('aria-current', 'true')
        page.evaluate('window.releasePoll()')
        page.locator('#trkRecords th.c-field a').click()
        expect(page.locator('#trkRecords th.c-field')).to_have_attribute('aria-sort', 'ascending')
        expect(rows.first).to_contain_text('00')
        page.locator('.trk-pager [rel="next"]').click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text('25')
        self.assertNotIn('updates=', page.url)
        page.go_back()
        expect(rows).to_have_count(25)
        page.go_forward()
        expect(rows).to_have_count(1)
        page.locator('.trk-per a', has_text='50').first.click()
        expect(rows).to_have_count(26)
        page.locator('[data-status-filter="failed"]').click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_have_attribute('data-status', 'failed')
        expect(page.locator('#trackerFields')).to_have_value('unsaved')
        self.assertTrue(page.evaluate('window.originalPage'))
        page.route('**/*updates=1*', lambda route: route.fulfill(
            json={'user': 'another-account', 'records_html': '<div>Foreign data</div>'}), times=1)
        page.locator('[data-status-filter="all"]').click()
        expect(page.locator('#trkRecords')).to_contain_text('追踪表已不可用')
        expect(page.locator('#trkRecords')).not_to_contain_text('Foreign data')

    def test_browser_back_from_a_designed_sheet_restores_the_visible_archive(self):
        TrackerSheet.objects.create(tracker=self.tracker, definition={
            'source': 'records', 'name': 'Readings', 'grain': 'Sample',
            'fields': [{'label': 'Reading', 'type': 'text', 'group': ''}],
            'view': {'kind': 'detail', 'rows': [], 'column': '', 'measures': []},
        })
        self.tracker.rows.create(status='done', values={'Reading': 'Sensor'})
        page = self.open_page(reverse('kb:tracker', args=[self.kb.slug]) + '?status=done')
        page.locator('[data-status-filter="failed"]').click()
        expect(page.locator('[data-status-filter="failed"]')).to_have_attribute('aria-current', 'true')
        page.locator('#trackerDesigner [data-archive] summary').click()
        page.locator('#trackerDesigner [data-tabs] button').click()
        expect(page.locator('#trkRecords')).to_be_hidden()
        expect(page.locator('#trackerDesigner [data-result]')).to_contain_text('Sensor')
        page.go_back()
        expect(page.locator('#trkRecords tr.trk-row')).to_contain_text('Sensor')
        expect(page.locator('#trkRecords')).to_be_visible()
        page.go_forward()
        expect(page.locator('#trkRecords')).to_be_hidden()
        expect(page.locator('#trackerDesigner [data-result]')).to_contain_text('Sensor')
        self.assertTrue(page.evaluate('window.originalPage'))

    def test_digest_history_paging_keeps_plan_draft_and_polls_only_the_current_page(self):
        plan = FeedReportPlan.objects.create(
            tracker=self.tracker, writes_tracker=True, created_by=self.owner, cron='0 8 * * *',
            spec={'days': 1, 'tracker_window': 'added', 'totals_only': False, 'instructions': 'Plan', 'sources': []})
        now = timezone.now()
        FeedReportDelivery.objects.bulk_create([
            FeedReportDelivery(plan=plan, scheduled_for=now - timedelta(hours=i), request_key=str(i),
                               status='pending' if i == 15 else 'skipped') for i in range(16)
        ])
        page = self.open_page(reverse('kb:digest_library_plan', args=[plan.pk]))
        page.locator('details.dg-panel summary').click()
        draft = page.locator('textarea[name="instructions"]')
        draft.fill('unsaved')
        history = page.locator('#digestHistory')
        history.locator('a').click()
        expect(history).to_have_attribute('data-pending', 'true')
        expect(history.locator('li')).to_have_count(1)
        self.assertNotIn('history=', page.url)
        with page.expect_response('**/?page=2&history=1', timeout=9000) as poll:
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.assertTrue(poll.value.ok)
        page.go_back()
        expect(history.locator('li')).to_have_count(15)
        page.go_forward()
        expect(history.locator('li')).to_have_count(1)
        expect(draft).to_have_value('unsaved')
        self.assertTrue(page.evaluate('window.originalPage'))

    def test_draft_pager_keeps_embedded_chat_inputs_and_clear_action(self):
        other = KnowledgeBase.objects.create(name='Comparison', slug='other', visibility='individual',
                                             created_by=self.owner)
        sources = [str(self.kb.pk), str(other.pk)]
        saved = DigestDesignDraft.objects.bulk_create([
            DigestDesignDraft(owner=self.owner, revision=1, source_ids=sources,
                              turns=[{'sources': sources, 'user': f'Design {i}', 'reply': 'Saved'}])
            for i in range(13)
        ])
        page = self.open_page(reverse('kb:digest_design_draft', args=[saved[-1].pk]) + '?embed=1')
        message = page.locator('#id_message')
        message.fill('unsent prompt')
        page.locator('.dg-source-picker summary').click()
        source = page.locator('[name=libraries]').first
        source.uncheck()
        page.locator('.dg-threads summary').click()
        drafts = page.locator('.dg-threads li')
        expect(drafts).to_have_count(12)
        with page.expect_response(lambda r: r.request.headers.get('x-digest-drafts') == '1') as fragment:
            page.locator('.dg-threads nav [rel=next]').click()
        self.assertNotIn('id="dgCompose"', fragment.value.text())
        expect(drafts).to_have_count(1)
        self.assertIn('embed=1', page.url)
        self.assertIn('draft_page=2', page.url)
        self.assertIn('embed=1', drafts.locator('a').get_attribute('href'))
        page.go_back()
        expect(drafts).to_have_count(12)
        page.go_forward()
        expect(drafts).to_have_count(1)
        expect(message).to_have_value('unsent prompt')
        expect(source).not_to_be_checked()
        self.assertTrue(page.evaluate('window.originalPage'))
        page.once('dialog', lambda dialog: dialog.accept())
        page.locator('#dgClear').click()
        expect(page.locator('.cx-msg-user')).to_have_count(0)
        self.assertIn('embed=1', page.url)
