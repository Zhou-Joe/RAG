"""A repeated field stays searchable on the tracker, including after a saved schema change."""
import json
from contextlib import contextmanager
from urllib.parse import parse_qs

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
            expect(page.locator('[data-sub-instruction]')).to_have_value('')
            expect(page.locator('[data-sub-date], [data-sub-column-name], [data-sub-design]')).to_have_count(0)
            with page.expect_navigation():
                page.locator('#trkConfigForm [type=submit]').click()
            expect(page.locator('[data-sub-name]')).to_have_value('Readings')
            expect(page.locator('[data-sub-labels]')).to_contain_text('Metric')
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

    def test_prompt_alone_updates_existing_table_without_resubmitting_schema(self):
        kb = KnowledgeBase.objects.create(name='Checks', slug='subtable-design', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        columns = [{'label':'Item', 'type':'text'}, {'label':'Value', 'type':'number'}]
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[
            {'label':'Date'}, {'label':'Checks', 'type':'subtable', 'fields':columns, 'date_field':'Date'}])
        hint = 'Always include units.'
        with self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            page.locator('.tracker-manage summary').click()
            page.locator('.tracker-manage a[href="#trkConfigForm"]').click()
            expect(page.locator('[data-sub-labels]')).to_have_text('Item · Value')
            expect(page.locator('.trk-sub-card select')).to_have_count(1)
            expect(page.locator('.trk-sub-card input')).to_have_count(0)
            page.locator('[data-sub-instruction]').fill(hint)
            with page.expect_request(lambda req: req.method == 'POST' and '/tracker/' in req.url) as post:
                with page.expect_navigation():
                    page.locator('#trkConfigForm [type=submit]').click()
            specs = json.loads(parse_qs(post.value.post_data)['subtable_specs'][0])
            self.assertEqual(specs, [{'label':'Checks', 'type':'subtable', 'auto':True, 'instruction':hint}])
            expect(page.locator('[data-sub-instruction]')).to_have_value(hint)
        tracker.refresh_from_db()
        self.assertEqual(tracker.fields[-1]['fields'], columns)
        self.assertEqual(tracker.fields[-1]['date_field'], 'Date')

    def test_create_multiple_automatic_detail_tables_with_optional_prompts(self):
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
            expect(page.locator('[data-sub-instruction]')).to_have_count(2)
            expect(page.locator('[data-sub-date], [data-sub-column-name], [data-sub-design]')).to_have_count(0)
            expect(card.locator('[data-sub-name] option[value=Readings]')).to_have_count(0)
            card.locator('[data-sub-instruction]').fill('Include the part number.')
            page.locator('#kbRecordFields').fill('Date,Readings')
            page.locator('#kbCreateSubmit').click()
            expect(page.locator('[data-sub-error]')).to_be_visible()
            page.locator('#kbRecordFields').fill('Date,Readings,Parts')
            page.locator('#kbCreateSubmit').click()
            expect(page.locator('#kbCreateDialog')).to_be_hidden()
        tracker = KbTracker.objects.get(kb__name='Daily checks')
        details = [f for f in tracker.fields if f.get('type') == 'subtable']
        self.assertEqual([f['label'] for f in details], ['Readings','Parts'])
        self.assertTrue(all(f['auto'] and not f.get('fields') for f in details))
        self.assertEqual([f.get('instruction', '') for f in details], ['', 'Include the part number.'])
