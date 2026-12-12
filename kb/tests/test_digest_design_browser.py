from concurrent.futures import ThreadPoolExecutor
from threading import Event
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
    def test_gateway_errors_preserve_inputs_and_allow_manual_save(self):
        owner = get_user_model().objects.create_user('designer')
        for i in range(2):
            KnowledgeBase.objects.create(name=f'Source {i}', slug=f'source-{i}', created_by=owner,
                                         visibility='individual')
        self.client.force_login(owner)
        url = self.live_server_url + reverse('kb:digest_design_new')
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page()
                page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                           'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(url)
                for box in page.locator('[name=libraries]').all():
                    box.check()
                message = page.locator('#id_message')
                message.fill('Compare each project')
                error = page.locator('#dgWork')
                for status, text in [(404, 'address'), (403, 'signed in'), (504, 'timed out')]:
                    page.route(url, lambda route: route.fulfill(status=status, content_type='text/html',
                               body='<html>Upstream failure</html>'), times=1)
                    page.locator('#dgChat [type=submit]').click()
                    expect(error).to_contain_text(f'HTTP {status}')
                    expect(error).to_contain_text(text)
                    expect(message).to_have_value('Compare each project')
                    expect(message).to_be_enabled()
                    expect(page.locator('[name=libraries]:checked')).to_have_count(2)
                page.locator('#dgMode').click()
                page.locator('#id_name').fill('Weekly report')
                page.locator('#id_fields').fill('Project,Margin')
                page.locator('#id_instructions').fill('Summarize by project')
                page.locator('#dgManual [type=submit]').click()
                expect(page.locator('#dgPlanTitle')).to_have_text('Weekly report')
                expect(page.locator('#dgReviewActions button')).to_have_count(2)
                expect(page.locator('#dgMessages .cx-msg-user, #dgMessages .dg-past')).to_have_count(0)
                expect(page.locator('#dgReviewActions button').last).to_be_in_viewport()
                page.locator('.dg-run-details > summary').click()
                expect(page.locator('.dg-run-details code')).to_be_visible()
                expect(page.locator('.dg-run-details [data-dg-trail] .cx-work')).to_be_visible()
            finally:
                browser.close()
        self.assertEqual(DigestDesignDraft.objects.get().revision, 1)
        self.assertFalse(FeedReportPlan.objects.exists())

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
                design = page.frame_locator("#ragChatFrame").frame_locator("#chatTaskFrame iframe")
                expect(design.get_by_role('heading', name='设计对话')).to_be_visible()
                design.get_by_label('筛选来源').fill('收入')
                design.get_by_label('收入库').check()
                expect(design.get_by_label('支出库')).to_be_hidden()
                design.get_by_label('筛选来源').fill('does-not-exist')
                expect(design.locator('#dgNoMatch')).to_be_visible()
                design.get_by_label('筛选来源').fill('')
                expect(design.locator('#dgNoMatch')).to_be_hidden()
                design.get_by_label('支出库').check()
                prompt = design.get_by_label('告诉 EnGenie 你的要求')
                prompt.fill('每天生成经营摘要')
                design.get_by_role('button', name='发送给 EnGenie').click()
                expect(design.get_by_role('heading', name='经营摘要')).to_be_visible()
                self.assertIn('/design/', design.locator('body').evaluate('() => location.pathname'))
                expect(design.get_by_text('整体一行', exact=True).last).to_be_visible()
                design.get_by_role('link', name='继续调整').click()
                expect(prompt).to_be_focused()
                prompt.fill('按项目分别写入')
                expect(design.get_by_role('button', name='确认创建并启用')).to_be_disabled()
                prompt.press('Control+Enter')
                expect(design.get_by_role('heading', name='项目经营')).to_be_visible()
                design.locator('body').evaluate('() => location.reload()')
                expect(design.get_by_text('初版按整体计算。')).to_be_visible()
                design.get_by_role('button', name='用当前数据预览').click()
                expect(design.get_by_role('heading', name='试运行预览')).to_be_visible()
                expect(design.locator('#dgPreview tbody tr')).to_have_count(2)
                expect(design.locator('#dgPreview tbody tr').last.get_by_text('0')).to_be_visible()
                def no_plan():
                    try:
                        return not FeedReportPlan.objects.exists()
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=1) as executor:
                    self.assertTrue(executor.submit(no_plan).result(10))
                self.assertTrue(design.locator('body').evaluate('() => document.documentElement.scrollWidth <= innerWidth'))
                page.set_viewport_size({'width': 1280, 'height': 900})
                page.emulate_media(color_scheme='dark')
                expect(design.get_by_role('heading', name='试运行预览')).to_be_visible()
                self.assertTrue(design.locator('body').evaluate('() => document.documentElement.scrollWidth <= innerWidth'))
                page.set_viewport_size({'width': 390, 'height': 844})
                design.get_by_role('button', name='确认创建并启用').click()
                expect(design.get_by_role('link', name='查看计划')).to_be_visible()
                design.get_by_role('link', name='查看计划').click()
                page.locator("#ragChatClose").click()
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
                page.get_by_label('告诉 EnGenie 你的要求').fill('改到每天九点')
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

    def test_reload_running_conversation_open_history_and_stop_a_followup(self):
        owner = get_user_model().objects.create_user('designer')
        for i in range(2):
            KnowledgeBase.objects.create(name=f'Source {i}', slug=f'source-{i}', created_by=owner,
                                         visibility='individual')
        self.client.force_login(owner)
        url = self.live_server_url + reverse('kb:digest_design_new')
        started, release = [Event(), Event()], [Event(), Event()]

        def delayed(messages, **kwargs):
            index = int(started[0].is_set())
            started[index].set()
            if not release[index].wait(20):
                raise TimeoutError
            return answer(proposal(name=('Project overview', 'Discarded')[index]))

        with (sync_playwright() as playwright, patch('kb.digest_design.infer_digest', side_effect=delayed) as model,
              ThreadPoolExecutor(max_workers=1) as pool, patch('kb.digest_design_activity._pool', pool)):
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={'width': 390, 'height': 844})
                page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                           'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(url)
                for box in page.locator('[name=libraries]').all():
                    box.check()
                message = page.locator('#id_message')
                message.fill('Compare costs')
                message.press('Shift+Enter')
                message.press_sequentially('by project')
                expect(message).to_have_value('Compare costs\nby project')
                message.press('Enter')
                expect(page.locator('#dgPending')).to_be_visible()
                self.assertTrue(started[0].wait(5))
                draft_url = page.url
                self.assertNotEqual(draft_url, url)
                page.reload()
                expect(page.locator('#dgPending')).to_contain_text('Compare costs')
                expect(page.locator('#dgLiveTrail')).to_contain_text('Inspect selected libraries')
                expect(page.locator('#dgStop')).to_be_enabled()
                release[0].set()
                expect(page.locator('#dgPlanTitle')).to_have_text('Project overview', timeout=10000)
                page.goto(url)
                page.locator('.dg-threads summary').click()
                page.locator('.dg-threads li a').click()
                expect(page).to_have_url(draft_url)
                expect(page.locator('.cx-turn .cx-user-text')).to_contain_text('by project')
                work = page.locator('[data-dg-trail] .cx-work')
                work.locator('summary').click()
                expect(work.locator('.cx-tool')).to_have_count(2)
                expect(work.locator('.cx-tool').first).to_be_visible()
                message.fill('Replace the plan')
                message.press('Enter')
                expect(page.locator('#dgStop')).to_be_enabled()
                self.assertTrue(started[1].wait(5))
                page.locator('#dgStop').click()
                expect(page.locator('#dgPhase')).to_have_text('已停止')
                expect(message).to_have_value('Replace the plan')
                release[1].set()
                pool.submit(lambda: None).result(timeout=10)
                page.reload()
                expect(page.locator('#dgPlanTitle')).to_have_text('Project overview')
                self.assertEqual(model.call_count, 2)
            finally:
                for gate in release:
                    gate.set()
                browser.close()
        draft = DigestDesignDraft.objects.get()
        self.assertEqual(len(draft.turns), 1)
        self.assertEqual(draft.active_turn['status'], 'cancelled')
        self.assertFalse(FeedReportPlan.objects.exists())
