from contextlib import contextmanager

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.digest_libraries import create_plan
from kb.models import DigestDesignDraft, Document, FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeBaseLink


class DigestGraphPreviewTests(StaticLiveServerTestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user('designer')
        self.client.force_login(self.owner)
        self.income, self.cost, self.budget, self.forecast = [
            KnowledgeBase.objects.create(name=name, slug=slug, created_by=self.owner, visibility='individual')
            for name, slug in [('收入库', 'income'), ('成本 <b>记录</b>', 'cost'),
                               ('Budget' * 14, 'budget'), ('预测库', 'forecast')]
        ]

    @contextmanager
    def designer(self, path, width=1440):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={'width': width, 'height': 900}, reduced_motion='reduce')
                page.set_default_timeout(6000)
                page.context.add_cookies([{'name': settings.SESSION_COOKIE_NAME, 'url': self.live_server_url,
                                           'value': self.client.cookies[settings.SESSION_COOKIE_NAME].value}])
                page.goto(self.live_server_url + path)
                yield page
            finally:
                browser.close()

    def test_preview_omits_inaccessible_sources_and_their_metadata(self):
        plan = create_plan(self.owner, [self.income, self.forecast], '经营汇总', '按月分析',
                           ['项目'], 7, '0 8 * * *', 'Asia/Shanghai')
        KbTracker.objects.create(kb=self.forecast, enabled=True)
        self.forecast.created_by = get_user_model().objects.create_user('private')
        self.forecast.save()
        page = self.client.get(reverse('kb:digest_design_edit', args=[plan.pk]))
        self.assertNotContains(page, self.forecast.name)
        self.assertNotContains(page, str(self.forecast.pk))
        self.assertTrue(page.context['graph_preview']['missing'])
        self.assertContains(page, '来源已删除或无法访问')

    def test_from_kb_wizard_widens_chat_only_during_design(self):
        KbTracker.objects.create(kb=self.income, enabled=True)
        with self.designer(reverse('kb:manage_list')) as page:
            page.get_by_role('button', name='＋ 新建知识库').click()
            page.get_by_role('radio', name='跨库分析追踪表', exact=False).check()
            page.get_by_role('button', name='下一步').click()
            chat = page.frame_locator('#ragChatFrame')
            design = chat.frame_locator('#chatTaskFrame iframe')
            expect(design.locator('#dgGraphBody')).to_be_visible()
            design.get_by_label(self.income.name).check()
            design.get_by_label(self.cost.name).check()
            for kb, label in [(self.income, '追踪表'), (self.cost, '文档')]:
                node = design.locator(f'#dgGraphSources [data-source-id="{kb.pk}"]')
                expect(node.locator('small')).to_have_text(label)
            expect(page.locator('#ragChatExpand')).to_have_attribute('aria-pressed', 'true')
            chat.locator('#chatTaskBack').click()
            expect(page.locator('#ragChatExpand')).to_have_attribute('aria-pressed', 'false')

    def test_graph_controls_edit_files_remove_restore_and_add_without_saving(self):
        plan = create_plan(self.owner, [self.income, self.cost], '收支汇总', '按项目汇总',
                           ['项目'], 7, '0 8 * * *', 'Asia/Shanghai')
        Document.objects.create(kb=self.income, status='completed', md_content='local', original_name='source.pdf')
        with self.designer(reverse('kb:digest_design_edit', args=[plan.pk])) as page:
            node = page.locator(f'#dgGraphSources [data-source-id="{self.income.pk}"]')
            check = page.locator(f'[name=libraries][value="{self.income.pk}"]')
            node.locator('.dg-node-edit').click()
            page.locator('#dgDocumentList input').check()
            page.locator('#dgDocumentsConfirm').click()
            expect(node).to_have_attribute('data-state', 'changed')
            expect(node.locator('small')).to_have_text('指定文档 · 1')
            node.get_by_role('button', name='移除依赖').click()
            expect(node).to_have_attribute('data-state', 'removed')
            expect(check).not_to_be_checked()
            expect(page.locator('[name=document_ids]')).to_have_value('{}')
            node.get_by_role('button', name='恢复依赖').click()
            expect(check).to_be_checked()
            expect(node.locator('small')).to_have_text('指定文档 · 1')
            page.set_viewport_size({'width': 390, 'height': 844})
            page.locator('#dgGraphToggle').click()
            page.locator('#dgGraphAdd').click()
            expect(page.locator('#dgFilter')).to_be_focused()
            page.locator('#dgFilter').fill(self.forecast.name)
            page.locator(f'[name=libraries][value="{self.forecast.pk}"]').check()
            expect(page.locator('#dgGraphCount')).to_have_text('3')
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        plan.refresh_from_db()
        self.assertEqual(plan.spec['sources'], [str(self.income.pk), str(self.cost.pk)])
        self.assertFalse(plan.spec.get('document_ids'))

    def test_source_rules_use_visible_labels_and_survive_manual_revisions(self):
        for kb in (self.income, self.cost):
            KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'编号'}, {'label':'金额'}])
        plan = create_plan(self.owner, [self.income, self.cost], '项目', '按项目汇总',
                           ['编号', '净额'], 7, '0 8 * * *', 'Asia/Shanghai')
        with self.designer(reverse('kb:digest_design_edit', args=[plan.pk])) as page:
            page.locator('#dgMode').click()
            page.locator('#dgManual .dg-source-options > summary').click()
            for kb, period in ((self.income, 'added'), (self.cost, 'all')):
                source = page.locator('#dgRules details').filter(has_text=kb.name)
                source.locator('summary').click()
                source.locator('[data-rule=window]').select_option(period)
                source.locator('[data-rule=join_key]').fill('编号')
                source.locator('[data-picker]').select_option('金额')
                expect(source.locator('[data-rule=columns]')).to_have_value('金额')
                if kb == self.income:
                    source.locator('[data-rule=driver]').check()
                source.locator('summary').click()
            page.locator('#dgManual [type=submit]').click()
            expect(page.locator('#dgProposal')).to_contain_text('驱动表')
            expect(page.locator('#dgProposal')).to_contain_text('关联试算')
            page.locator('#dgMode').click()
            expect(page.locator(f'[name=source_{self.cost.pk}_window]')).to_have_value('all')

    def test_new_graph_is_local_and_follows_manual_draft(self):
        with self.designer(reverse('kb:digest_design_new') + '?kb=income') as page:
            graph = page.locator('#dgGraph')
            expect(graph).to_be_visible()
            chat = page.locator('.dg-chat').bounding_box()
            self.assertLessEqual(graph.bounding_box()['x'] + graph.bounding_box()['width'], chat['x'] + 1)
            nodes = graph.locator('#dgGraphSources [data-source-id]')
            expect(nodes).to_have_count(1)
            expect(nodes).to_contain_text(self.income.name)
            expect(nodes).to_have_attribute('data-state', 'added')
            requests = []
            page.on('request', lambda r: requests.append(r.url) if r.resource_type in ('fetch', 'xhr') else None)
            cost = page.locator(f'[name=libraries][value="{self.cost.pk}"]')
            cost.check()
            expect(nodes).to_have_count(2)
            expect(graph).to_contain_text(self.cost.name)
            page.locator('#dgFilter').fill('收入')
            expect(cost).to_be_hidden()
            expect(nodes).to_have_count(2)
            page.locator('#dgFilter').clear()
            cost.uncheck()
            expect(nodes).to_have_count(1)
            cost.check()
            page.locator('#dgMode').click()
            name = '分析 <em>结果</em>'
            page.locator('#id_name').fill(name)
            expect(graph.locator('#dgGraphTarget')).to_have_text(name)
            expect(graph.locator('#dgGraphTarget em')).to_have_count(0)
            self.assertEqual(requests, [])
            page.locator('#id_fields').fill('项目,净额')
            page.locator('#id_instructions').fill('按项目汇总')
            page.locator('#dgManual [type=submit]').click()
            expect(page.locator('#dgPlanTitle')).to_have_text(name)
            expect(graph.locator('#dgGraphTarget')).to_have_text(name)
            expect(nodes).to_have_count(2)
            page.locator('.dg-source-picker summary').click()
            cost.uncheck()
            expect(nodes).to_have_count(1)
            expect(page.locator('#dgReviewActions button').last).to_be_disabled()
        self.assertEqual(DigestDesignDraft.objects.count(), 1)
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertFalse(KnowledgeBaseLink.objects.exists())

    def test_pin_across_pages_search_and_edit_the_saved_selection(self):
        KbTracker.objects.create(kb=self.income, enabled=True)
        Document.objects.bulk_create([Document(kb=self.income, status='completed', md_content='local',
                                               original_name=f'Contract-{i:02d}.pdf') for i in range(32)])
        trigger = f'[data-dg-documents="{self.income.pk}"]'
        graph = f'#dgGraphSources [data-source-id="{self.income.pk}"]'
        with self.designer(reverse('kb:digest_design_new')) as page:
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.get_by_label(self.income.name).check()
            page.get_by_label(self.cost.name).check()
            page.locator(trigger).click()
            rows = page.locator('#dgDocumentList input')
            expect(rows).to_have_count(30)
            first = rows.first.get_attribute('value')
            rows.first.check()
            page.locator('#dgDocumentsNext').click()
            expect(rows).to_have_count(2)
            remaining = rows.evaluate_all('items => items.map(el => el.value)')
            page.locator('#dgDocumentsPage').check()
            page.locator('#dgDocumentSearch').fill('Contract-15')
            expect(rows).to_have_count(1)
            page.locator('#dgDocumentsSelected').click()
            expect(rows).to_have_count(3)
            page.locator('#dgDocumentsConfirm').click()
            expect(page.locator(graph + ' small')).to_have_text('指定文档 · 3')
            page.locator('#dgMode').click()
            page.locator('#id_name').fill('Money')
            page.locator('#id_fields').fill('Total')
            page.locator('#id_instructions').fill('Sum contracts')
            page.locator('#dgManual [type=submit]').click()
            expect(page.locator('#dgPlanTitle')).to_have_text('Money')
            expect(page.locator(graph + ' small')).to_have_text('指定文档 · 3')
            page.locator('.dg-source-picker summary').click()
            page.locator(trigger).click()
            page.locator('#dgDocumentsAuto').click()
            review = page.locator('#dgReviewActions button').last
            expect(review).to_be_disabled()
            page.reload()
            expect(review).to_be_enabled()
            review.click()
            expect(page.locator('.dg-pinned summary')).to_contain_text('3')
            page.get_by_role('link', name='与 EnGenie 调整方案').click()
            page.set_viewport_size({'width': 390, 'height': 844})
            page.locator('.dg-source-picker summary').click()
            page.locator(trigger).click()
            page.locator('#dgDocumentsSelected').click()
            expect(rows).to_have_count(3)
            self.assertTrue(page.locator('#dgDocuments').evaluate('d => d.scrollWidth <= d.clientWidth + 1'))
            # Unchecking immediately removes that row from the selected-only view.
            rows.last.click()
            expect(rows).to_have_count(2)
            page.locator('#dgDocumentsConfirm').click()
            expect(page.locator(graph)).to_have_attribute('data-state', 'changed')
            self.assertEqual(errors, [])
        plan = FeedReportPlan.objects.get()
        self.assertCountEqual(plan.spec['document_ids'][str(self.income.pk)], [first, *remaining])

    def test_edit_compares_current_selection_with_persisted_links(self):
        plan = create_plan(self.owner, [self.income, self.cost], '收支汇总', '按项目汇总',
                           ['项目'], 7, '0 8 * * *', 'Asia/Shanghai')
        left, right = sorted([plan.tracker.kb, self.forecast], key=lambda kb: kb.pk)
        KnowledgeBaseLink.objects.create(left=left, right=right, created_by=self.owner)
        original = list(KnowledgeBaseLink.objects.values())
        with self.designer(reverse('kb:digest_design_edit', args=[plan.pk])) as page:
            def node(kb):
                return page.locator(f'#dgGraphSources [data-source-id="{kb.pk}"]')

            expect(page.locator('#dgGraphTarget')).to_have_text('收支汇总')
            expect(node(self.income)).to_have_attribute('data-state', 'saved')
            cost = page.locator(f'[name=libraries][value="{self.cost.pk}"]')
            cost.uncheck()
            expect(node(self.cost)).to_have_attribute('data-state', 'removed')
            page.locator(f'[name=libraries][value="{self.budget.pk}"]').check()
            expect(node(self.budget)).to_have_attribute('data-state', 'added')
            page.locator(f'[name=libraries][value="{self.forecast.pk}"]').check()
            expect(node(self.forecast)).to_have_attribute('data-state', 'conflict')
            cost.check()
            expect(node(self.cost)).to_have_attribute('data-state', 'saved')
        self.assertEqual(list(KnowledgeBaseLink.objects.values()), original)
        plan.refresh_from_db()
        self.assertEqual(plan.spec['sources'], [str(self.income.pk), str(self.cost.pk)])

    def test_narrow_embedded_graph_opens_without_losing_input_or_overflowing(self):
        with self.designer(reverse('kb:digest_design_new') + '?embed=1', width=390) as page:
            toggle = page.locator('#dgGraphToggle')
            body = page.locator('#dgGraphBody')
            expect(body).to_be_hidden()
            page.locator('#id_message').fill('按月对比')
            page.locator(f'[name=libraries][value="{self.budget.pk}"]').check()
            toggle.click()
            expect(body).to_be_visible()
            expect(body).to_contain_text(self.budget.name)
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            toggle.click()
            expect(body).to_be_hidden()
            expect(page.locator('#id_message')).to_have_value('按月对比')
