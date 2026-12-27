"""Exercise complete library tab changes without replacing the application shell."""
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.digest_libraries import create_plan
from kb.models import Document, FeedReportPlan, KbTracker, KnowledgeBase


class LibraryTabSwitchingTests(StaticLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user('library-tabs')
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name='Readings', slug='library-tabs', is_folder=True,
                                               visibility='individual', created_by=self.owner)
        child = KnowledgeBase.objects.create(name='Files', slug='library-tab-files', parent=self.kb)
        doc = Document.objects.create(kb=child, original_name='Meter.pdf', file_type='pdf', status='completed')
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': 'Name'}])
        self.tracker.rows.create(document=doc, status='done', values={'Name': 'Alpha'})

    def open_page(self, view):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(**launch_options())
        self.addCleanup(browser.close)
        page = browser.new_page(reduced_motion='reduce')
        page.set_default_timeout(6000)
        page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                   'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
        self.errors, self.navigations = [], []
        page.on('pageerror', lambda exc: self.errors.append(str(exc)))
        page.goto(self.live_server_url + reverse('kb:' + view, args=[self.kb.slug]))
        page.on('request', lambda request: self.navigations.append(request.url)
                if request.is_navigation_request() and request.frame == page.main_frame else None)
        page.evaluate("""() => {
            window.originalShell = ['sidebar', 'ragAssistant', 'pageContent'].map(id => document.getElementById(id));
        }""")
        self.page = page
        return page

    def check_tab(self, label):
        expect(self.page.locator('.library-nav a[aria-current="page"]')).to_have_text(label)
        self.assertTrue(self.page.evaluate("""() => window.originalShell?.every(
            node => node && node.isConnected && node === document.getElementById(node.id))"""))
        self.assertEqual(self.navigations, [])
        self.assertEqual(self.errors, [])

    def switch(self, label):
        anchor = self.page.locator('.library-nav').get_by_role('link', name=label, exact=True)
        path = urlsplit(anchor.get_attribute('href')).path
        anchor.click()
        self.check_tab(label)
        self.assertEqual(urlsplit(self.page.url).path, path)

    def test_all_tabs_remount_once_and_preserve_the_shell_and_history(self):
        page = self.open_page('manage_detail')
        self.check_tab('文档')
        self.switch('追踪表')
        page.locator('[data-tracker-settings]').click()
        expect(page.locator('#trackerFields')).to_be_focused()
        self.switch('数据分析')
        expect(page.locator('#feedKbSummaryBody tr:first-child td:nth-child(2)')).to_have_text('1')
        expect(page.locator('#feedKbRangeNote .notranslate')).to_have_count(1)
        self.switch('投递计划')
        example = page.locator('#connectorWelcome .cx-prompt').first
        example.click()
        expect(page.locator('#connectorPrompt')).to_have_value(example.get_attribute('data-prompt'))
        page.locator('#connectorPrompt').clear()
        self.switch('文档')
        page.locator('#descEditBtn').click()
        expect(page.locator('#kbEditDialog')).to_be_visible()
        page.locator('#descCancelBtn').click()
        self.switch('追踪表')
        # A leaked document handler would expand and immediately collapse this row.
        toggle = page.locator('#trkRecords .trk-expand')
        toggle.click()
        expect(page.locator('#trkRecords .trk-detail')).to_be_visible()
        toggle.click()
        expect(page.locator('#trkRecords .trk-detail')).to_be_hidden()
        page.locator('[data-tracker-settings]').click()
        references = page.locator('[data-config-tab="references"]')
        references.click()
        expect(references).to_be_focused()
        expect(references).to_have_attribute('aria-selected', 'true')
        expect(page.locator('[data-ref-query]')).to_be_visible()
        page.go_back()
        self.check_tab('文档')
        page.go_back()
        self.check_tab('投递计划')
        page.go_back()
        self.check_tab('数据分析')
        expect(page.locator('#feedKbRangeNote .notranslate')).to_have_count(1)
        page.go_forward()
        self.check_tab('投递计划')
        expect(page.locator('#connectorPrompt')).to_be_enabled()
        self.assertEqual(self.errors, [])

    def open_tracker_library_editor(self):
        page = self.page
        url = page.url
        page.locator('.library-actions [aria-label="管理知识库"]').click()
        dialog = page.locator('#kbEditDialog')
        expect(dialog).to_have_count(1)
        expect(dialog.locator('#descForm')).to_be_visible()
        deletion = dialog.locator('#kbDeleteForm')
        expect(deletion).to_have_count(1)
        self.assertEqual(urlsplit(deletion.evaluate('form => form.action')).path,
                         reverse('kb:manage_delete', args=[self.kb.slug]))
        expect(dialog.locator('button[form="kbDeleteForm"]')).to_have_count(1)
        self.check_tab('追踪表')
        self.assertEqual(page.url, url)
        return dialog

    def test_tracker_library_editor_keeps_tracker_mounted_on_direct_load_and_return(self):
        page = self.open_page('tracker')
        rename = reverse('kb:kb_rename', args=[self.kb.slug])
        delete = reverse('kb:manage_delete', args=[self.kb.slug])
        writes = []

        def record_write(request):
            path = urlsplit(request.url).path
            if request.method == 'POST' and path in (rename, delete):
                writes.append(path)

        page.on('request', record_write)
        current_name = self.kb.name
        for i, new_name in enumerate(('Weekly readings', 'Monthly readings')):
            if i:
                self.switch('文档')
                expect(page.locator('.library-head h1')).to_contain_text(current_name)
                self.switch('追踪表')
            tracker_url = page.url
            page.locator('[data-tracker-settings]').click()
            fields = page.locator('#trackerFields')
            fields.fill('Unsaved extraction draft')
            page.evaluate("window.originalFields = document.getElementById('trackerFields')")

            dialog = self.open_tracker_library_editor()
            name = dialog.locator('#descForm [name=name]')
            expect(name).to_have_value(current_name)
            name.fill('Cancelled rename')
            dialog.locator('#descCancelBtn').click()
            expect(dialog).to_be_hidden()
            expect(page.locator('.library-head h1')).to_contain_text(current_name)
            self.assertEqual(writes, [rename] * i)

            dialog = self.open_tracker_library_editor()
            expect(name).to_have_value(current_name)
            name.fill(new_name)
            dialog.locator('#descSaveBtn').click()
            expect(dialog).to_be_hidden()
            expect(page.locator('.library-head h1')).to_contain_text(new_name)
            expect(fields).to_be_visible()
            expect(fields).to_have_value('Unsaved extraction draft')
            self.assertTrue(fields.evaluate('node => node === window.originalFields'))
            self.assertEqual(page.url, tracker_url)
            self.assertEqual(writes, [rename] * (i + 1))
            self.check_tab('追踪表')
            current_name = new_name

    def test_digest_tracker_editor_keeps_the_private_scope_and_plan_link(self):
        other = KnowledgeBase.objects.create(name='Costs', slug='library-costs', created_by=self.owner,
                                             visibility='individual')
        plan = create_plan(self.owner, [self.kb, other], 'Summary', 'By month', ['Total'],
                           7, '0 8 * * *', 'Asia/Shanghai')
        self.kb = plan.tracker.kb
        page = self.open_page('tracker')
        dialog = self.open_tracker_library_editor()
        expect(dialog.locator('[name=access_level]')).to_have_count(0)
        expect(dialog.locator('.library-shortcuts a').first).to_have_attribute(
            'href', reverse('kb:digest_library_plan', args=[plan.pk]))
        dialog.locator('#kbEditDescription').fill('Monthly summary')
        dialog.locator('#descSaveBtn').click()
        expect(dialog).to_be_hidden()
        self.check_tab('追踪表')
        dialog = self.open_tracker_library_editor()
        expect(dialog.locator('#kbEditDescription')).to_have_value('Monthly summary')
        dialog.locator('#descCancelBtn').click()
        page.reload()
        expect(page.locator('#kbEditDescription')).to_have_value('Monthly summary')
        expect(page.locator('#descForm [name=access_level]')).to_have_count(0)

    def test_spreadsheet_tracker_library_editor_opens_in_place(self):
        self.kb.table_query = True
        self.kb.save(update_fields=['table_query'])
        page = self.open_page('tracker')
        dialog = self.open_tracker_library_editor()
        expect(dialog.locator('#descForm [name=name]')).to_have_value(self.kb.name)
        dialog.locator('#descCancelBtn').click()
        expect(dialog).to_be_hidden()
        self.check_tab('追踪表')

    def test_failed_or_superseded_request_keeps_the_correct_tab(self):
        page = self.open_page('manage_detail')
        link = page.locator('.library-nav #trkEntry')
        tracker_url = self.live_server_url + link.get_attribute('href')
        page.route(tracker_url, lambda route: route.fulfill(status=503, body='Unavailable'), times=1)
        link.click()
        expect(page.locator('.toast-err')).to_be_visible()
        self.check_tab('文档')
        expect(page.locator('.library-nav[aria-busy=true]')).to_have_count(0)
        # Cache a real response before starting analysis. SQLite LiveServerTestCase shares
        # a single connection across requests, so avoid two concurrent backend queries.
        tracker_response = page.request.get(tracker_url)
        self.assertTrue(tracker_response.ok)
        page.route(tracker_url, lambda route: route.fulfill(response=tracker_response), times=1)
        # Simulate a slow server whose response reaches the browser despite cancellation.
        page.evaluate("""() => {
            const original = window.fetch;
            window.fetch = (url, options) => {
                window.fetch = original;
                return new Promise(resolve => {
                    window.releaseTracker = () => resolve(original(url, {cache:'no-store'}));
                });
            };
        }""")
        link.click()
        expect(link).to_have_class('is-loading')
        self.switch('数据分析')
        expect(page.locator('#feedKbSummaryBody tr:first-child td:nth-child(2)')).to_have_text('1')
        with page.expect_response(tracker_url):
            page.evaluate('window.releaseTracker()')
        self.check_tab('数据分析')
        page.go_back()
        self.check_tab('文档')

    def test_late_delivery_refresh_cannot_reload_the_next_tab(self):
        FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.owner)
        page = self.open_page('tracker_delivery')
        self.check_tab('投递计划')
        # Return a stale permissions change even if the browser aborted the old poll.
        page.evaluate("""() => {
            const original = window.fetch;
            const target = document.getElementById('connectorPage').dataset.activityUrl;
            window.fetch = (url, options) => {
                if (new URL(url, location.href).pathname !== new URL(target, location.href).pathname)
                    return original(url, options);
                window.fetch = original;
                return new Promise(resolve => {
                    window.releaseActivity = () => resolve(Response.json({plan_editable:false}));
                });
            };
            window.oldRefresh = window.TrackerDelivery.refresh();
        }""")
        page.wait_for_function('!!window.releaseActivity')
        self.switch('文档')
        page.evaluate('async () => { window.releaseActivity(); await window.oldRefresh; }')
        self.check_tab('文档')
        page.locator('#descEditBtn').click()
        expect(page.locator('#kbEditDialog')).to_be_visible()
        self.assertEqual(self.errors, [])
