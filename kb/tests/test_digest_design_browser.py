from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.db import connections
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb import feed_reports
from kb.browser_runtime import launch_options
from kb.models import DigestDesignDraft, FeedReportPlan, KbTracker, KnowledgeBase
from kb.tests.test_digest_design import answer, proposal


class DigestDesignBrowserTests(StaticLiveServerTestCase):
    def test_new_template_rehearsal_correction_approval_and_existing_plan(self):
        owner = get_user_model().objects.create_user('designer')
        for index, name in enumerate(('收入库', '支出库')):
            kb = KnowledgeBase.objects.create(name=name, slug=f'ledger-{index}', created_by=owner, visibility='individual')
            tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label': '项目'}, {'label':'金额'}])
            tracker.rows.create(status='done', values={'项目': 'A', '金额': 10-index})
        self.client.force_login(owner)
        first = proposal(name='经营摘要', fields=['净额'], row_grain='整体一行')
        second = proposal(name='项目经营')
        with (sync_playwright() as playwright, patch('kb.digest_design.infer_digest', side_effect=[
            answer(first, '初版按整体计算。'), answer(second, '改为每个项目一行。'),
            answer(proposal(name='项目经营', cron='0 9 * * *'), '改到每天九点。')]),
              patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[{"项目":"A","净额":1},{"项目":"B","净额":0}]}', 'fixture'))):
            browser = playwright.chromium.launch(**launch_options())
            try:
                context = browser.new_context(viewport={'width':390,'height':844})
                context.add_cookies([{'name':settings.SESSION_COOKIE_NAME,'value':self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                                      'url':self.live_server_url}])
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda exc: errors.append(str(exc)))
                page.goto(self.live_server_url + reverse('kb:manage_list'))
                page.get_by_role('button', name='＋ 新建知识库').click()
                page.get_by_role('radio', name='跨库分析追踪表', exact=False).check()
                page.get_by_role('button', name='下一步').click()
                expect(page.get_by_role('heading', name='设计对话')).to_be_visible()
                page.get_by_label('筛选来源').fill('收入')
                page.get_by_label('收入库').check()
                expect(page.get_by_label('支出库')).to_be_hidden()
                page.get_by_label('筛选来源').fill('')
                page.get_by_label('支出库').check()
                prompt = page.get_by_label('告诉 EnGenie 你的要求')
                prompt.fill('每天生成经营摘要')
                page.get_by_role('button', name='发送给 EnGenie').click()
                expect(page.get_by_role('heading', name='经营摘要')).to_be_visible()
                self.assertIn('/design/', page.url)
                expect(page.get_by_text('整体一行', exact=True).last).to_be_visible()
                page.get_by_role('link', name='继续调整').click()
                expect(prompt).to_be_focused()
                prompt.fill('按项目分别写入')
                expect(page.get_by_role('button', name='确认创建并启用')).to_be_disabled()
                prompt.press('Control+Enter')
                expect(page.get_by_role('heading', name='项目经营')).to_be_visible()
                page.reload()
                expect(page.get_by_text('初版按整体计算。')).to_be_visible()
                page.get_by_role('button', name='用当前数据预览').click()
                expect(page.get_by_role('heading', name='试运行预览')).to_be_visible()
                expect(page.locator('#dgPreview tbody tr')).to_have_count(2)
                expect(page.locator('#dgPreview tbody tr').last.get_by_text('0')).to_be_visible()
                def no_plan():
                    try:
                        return not FeedReportPlan.objects.exists()
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=1) as executor:
                    self.assertTrue(executor.submit(no_plan).result(10))
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                page.set_viewport_size({'width': 1280, 'height': 900})
                page.emulate_media(color_scheme='dark')
                expect(page.get_by_role('heading', name='试运行预览')).to_be_visible()
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                page.set_viewport_size({'width': 390, 'height': 844})
                page.get_by_role('button', name='确认创建并启用').click()
                expect(page.get_by_role('button', name='立即运行一次')).to_be_visible()
                page.get_by_role('button', name='立即运行一次').click()
                def run():
                    try:
                        return [r.digest for r in feed_reports.run_due()]
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=1) as executor:
                    self.assertEqual(executor.submit(run).result(20), [{'written': 2}])
                expect(page.get_by_text('已写入', exact=True)).to_be_visible(timeout=12000)
                page.get_by_role('link', name='与 EnGenie 调整方案').click()
                expect(page.get_by_text('改为每个项目一行。')).to_be_visible()
                prompt.fill('改到每天九点')
                page.get_by_role('button', name='发送给 EnGenie').click()
                expect(page.get_by_role('button', name='确认更新计划')).to_be_visible()
                page.get_by_role('button', name='确认更新计划').click()
                expect(page.get_by_role('link', name='打开结果追踪表')).to_be_visible()
                page.get_by_role('link', name='打开结果追踪表').click()
                expect(page.locator('td[title="项目：A"]')).to_be_visible()
                expect(page.locator('td[title="项目：B"]')).to_be_visible()
                self.assertEqual(errors, [])
            finally:
                browser.close()
        self.assertEqual(FeedReportPlan.objects.get().cron, '0 9 * * *')
        self.assertEqual(DigestDesignDraft.objects.count(), 1)
