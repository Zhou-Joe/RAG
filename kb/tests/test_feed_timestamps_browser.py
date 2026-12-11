import tempfile
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb import connector_agent
from kb.browser_runtime import launch_options
from kb.models import KbTracker, KnowledgeBase, KnowledgeFeed
from kb.tests.test_connector import FakeModel, call


class FeedTimestampBrowserTests(StaticLiveServerTestCase):
    def test_edit_existing_push_task_and_confirm_timestamp_on_mobile(self):
        owner = get_user_model().objects.create_user('time-browser-owner', is_staff=True)
        kb = KnowledgeBase.objects.create(name='Readings', slug='readings', is_folder=True, created_by=owner, category='business')
        feed = KnowledgeFeed.objects.create(kb=kb, name=kb.name, mode='push', created_by=owner)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'设备时间'}])
        row = tracker.rows.create(feed=feed, external_id='r1', status='done', values={'设备时间':'2020-12-31T18:00:00Z'})
        self.client.force_login(owner)
        session = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        model = FakeModel([call('preview_feed_timestamp', {'field':'设备时间', 'output_format':'DD/MM/YYYY',
                                                            'update_history':True, 'timezone_name':'Asia/Shanghai'})])
        with tempfile.TemporaryDirectory() as directory, override_settings(DATA_DIR=Path(directory)), \
                patch('kb.agent._get_llm', return_value=model), patch('kb.collector_api.start_async', side_effect=connector_agent.run), \
                sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={'width':390, 'height':844}, reduced_motion='reduce')
                context.add_cookies([{'name':settings.SESSION_COOKIE_NAME, 'value':session, 'url':self.live_server_url}])
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(self.live_server_url + reverse('kb:feeds') + '?kb=readings')
                page.locator('button[data-action="edit"]').click()
                page.locator('#feedTimestampLink').click()
                builder = page.frame_locator('#ragChatFrame').frame_locator('#chatTaskFrame iframe')
                prompt = builder.locator('#connectorPrompt')
                expect(prompt).to_have_attribute('placeholder', '例如：用「发生时间」作记录时间，显示为 YYYY-MM-DD，新老数据一起更新。')
                prompt.fill('用设备时间作为记录时间，显示为日/月/年，新老数据一起改')
                builder.locator('#connectorSend').click()
                card = builder.locator('.cx-preview').last
                expect(card).to_contain_text('2020-12-31T18:00:00Z')
                expect(card).to_contain_text('01/01/2021')
                expect(card).to_contain_text('新数据和已有记录')
                card.locator('[data-cx-enable]').click()
                expect(card).to_contain_text('时间戳规则已保存')
                page.locator('#ragChatClose').click()
                page.reload()
                page.locator('button[data-action="edit"]').click()
                page.locator('#feedTimestampLink').click()
                expect(builder.locator('.cx-preview').last).to_contain_text('01/01/2021')
                self.assertTrue(builder.locator('body').evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'))
                self.assertFalse(errors, errors)
            finally:
                browser.close()
        row.refresh_from_db()
        self.assertEqual(row.event_time_text, '01/01/2021')
        self.assertFalse(feed.runs.exists())
