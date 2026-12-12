"""A repeated field stays searchable on the tracker, including after a saved schema change."""
import json
from contextlib import contextmanager

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import Document, KbTracker, KnowledgeBase


class SubtableBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user('subtable-owner')
        self.client.force_login(self.owner)

    @contextmanager
    def browser_page(self, path):
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={'width':390, 'height':844}, reduced_motion='reduce')
                page.set_default_timeout(6000)
                page.context.add_cookies([{'name':settings.SESSION_COOKIE_NAME, 'url':self.live_server_url,
                                           'value':cookie}])
                errors = []
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.goto(self.live_server_url + path)
                yield page
                self.assertEqual(errors, [])
            finally:
                browser.close()

    def test_discover_columns_from_json_then_filter_details_and_edit_long_record(self):
        kb = KnowledgeBase.objects.create(name='Readings', slug='subtable-tracker', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        child = KnowledgeBase.objects.create(name='Files', slug='subtable-files', parent=kb)
        doc = Document.objects.create(kb=child, original_name='Meter.pdf', file_type='pdf', status='completed')
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'Day'}, {'label':'Readings'}])
        data = [{'Metric':f'Pump #{i}', 'Value':i} for i in range(85)]
        tracker.rows.create(document=doc, status='done', values={'Day':'2026-11-10', 'Readings':json.dumps(data)})
        with self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            page.locator('.tracker-manage summary').click()
            page.locator('.tracker-manage a[href="#trkConfigForm"]').click()
            page.locator('[data-sub-add]').click()
            page.locator('[data-sub-name]').select_option('Readings')
            page.locator('[data-sub-date]').select_option('Day')
            page.locator('[data-sub-suggest]').click()
            expect(page.locator('[data-sub-column-name]')).to_have_count(2)
            expect(page.locator('[data-sub-column-type]').nth(1)).to_have_value('number')
            with page.expect_navigation():
                page.locator('#trkConfigForm [type=submit]').click()
            expect(page.locator('[data-sub-name]')).to_have_value('Readings')
            expect(page.locator('[data-sub-date]')).to_have_value('Day')
            page.locator('.trk-row [data-detail-index]').click()
            dialog = page.locator('#trackerDetailDialog')
            expect(dialog.locator('tbody tr')).to_have_count(85)
            dialog.locator('input').fill('#84')
            expect(dialog.locator('tbody tr:visible')).to_have_count(1)
            expect(dialog.locator('tbody tr:visible td').last).to_have_text('84')
            self.assertLessEqual(dialog.evaluate('el=>el.scrollWidth'), 390)
            dialog.locator('[data-detail-close]').click()
            page.locator('.trk-edit').click()
            page.locator('#trackerCellField').select_option('Readings')
            self.assertEqual(json.loads(page.locator('#trackerCellValue').input_value()), data)
            page.locator('#trackerCellField').select_option('Day')
            expect(page.locator('#trackerCellValue')).to_have_attribute('maxlength','2000')

    def test_design_is_opt_in_and_preserves_manual_columns_in_both_editors(self):
        kb = KnowledgeBase.objects.create(name='Checks', slug='subtable-design', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'Date'}, {'label':'Checks'}])
        calls = []

        def respond(route):
            calls.append(route.request.post_data_json)
            route.fulfill(json={'ok':True, 'fields':[{'label':'Item','type':'number'},
                                                      {'label':'Value','type':'number'}]})

        with self.browser_page(reverse('kb:manage_list')) as page:
            page.route('**' + reverse('kb:subtable_suggest'), respond)
            for existing in (False, True):
                if existing:
                    page.goto(self.live_server_url + reverse('kb:tracker', args=[kb.slug]))
                    page.locator('.tracker-manage summary').click()
                    page.locator('.tracker-manage a[href="#trkConfigForm"]').click()
                else:
                    page.locator('#openKbCreate').click()
                    page.locator('[name=purpose][value=records]').check()
                    page.locator('#kbCreateNext').click()
                    page.locator('#kbRecordFields').fill('Date,Checks')
                page.locator('[data-sub-add]').click()
                page.locator('[data-sub-name]').select_option('Checks')
                page.locator('[data-sub-column-name]').fill('Item')
                page.locator('[data-sub-design]').click()
                page.locator('[data-sub-generate]').click()
                expect(page.locator('[data-sub-error]')).to_be_visible()
                page.locator('[data-sub-instruction]').fill('One row per finding')
                self.assertEqual(len(calls), int(existing))
                page.locator('[data-sub-generate]').click()
                expect(page.locator('[data-sub-column-name]')).to_have_count(2)
                expect(page.locator('[data-sub-column-name]').last).to_have_value('Value')
                expect(page.locator('[data-sub-column-type]').first).to_have_value('text')
                expect(page.locator('[data-sub-column-type]').last).to_have_value('number')
                expect(page.locator('[data-sub-notice]')).to_be_visible()
                expected = {'label':'Checks','instruction':'One row per finding','parents':['Date','Checks']}
                if existing:
                    expected['kb_slug'] = kb.slug
                self.assertEqual(calls[-1], expected)
        tracker.refresh_from_db()
        self.assertEqual(tracker.fields, [{'label':'Date'}, {'label':'Checks'}])

    def test_create_multiple_detail_tables_and_validate_names(self):
        with self.browser_page(reverse('kb:manage_list')) as page:
            page.locator('#openKbCreate').click()
            page.locator('[name=purpose][value=records]').check()
            page.locator('#kbCreateNext').click()
            page.locator('#kbCreateName').fill('Daily checks')
            page.locator('#kbAccessLevel').select_option('individual')
            page.locator('#kbRecordFields').fill('Date,Readings,Parts')
            for field in ('Readings', 'Parts'):
                page.locator('[data-sub-add]').click()
                card = page.locator('.trk-sub-card').last
                card.locator('[data-sub-name]').select_option(field)
                card.locator('[data-sub-date]').select_option('Date')
                card.locator('[data-sub-column-name]').fill('Item')
            card.locator('[data-sub-add-column]').click()
            card.locator('[data-sub-column-name]').last.fill('Date')
            page.locator('#kbCreateSubmit').click()
            expect(page.locator('[data-sub-error]')).to_be_visible()
            card.locator('[data-sub-column-name]').last.fill('Count')
            card.locator('[data-sub-column-type]').last.select_option('number')
            page.locator('#kbCreateSubmit').click()
            expect(page.locator('#kbCreateDialog')).to_be_hidden()
        tracker = KbTracker.objects.get(kb__name='Daily checks')
        self.assertEqual([f['label'] for f in tracker.fields if f.get('type')=='subtable'], ['Readings','Parts'])
        self.assertEqual(tracker.fields[-1]['fields'][-1], {'label':'Count','type':'number'})
