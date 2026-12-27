"""A repeated field stays searchable on the tracker, including after a saved schema change."""
import json
from contextlib import contextmanager
from unittest.mock import patch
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

    def test_ai_drafts_fields_from_local_groups_then_saves_the_edited_subtable(self):
        kb = KnowledgeBase.objects.create(name='Parts', slug='parts-design', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label': '型号'}])
        for i in range(3):
            item = tracker.items.create(name=f'设备 {i}')
            child = KnowledgeBase.objects.create(name=item.name, slug=f'part-{i}', parent=kb)
            Document.objects.create(kb=child, tracker_item=item, original_name=f'parts-{i}.txt',
                                    status='completed', file_type='txt',
                                    md_content=f'型号 MX-{i}。材料清单\n名称 数量\n螺栓 8\n垫片 4')
            tracker.rows.create(item=item, status='done', values={'型号': f'MX-{i}'})
        suggestion = {'fields': [{'label': '型号'}, {'label': '材料清单', 'type': 'subtable',
                                                   'columns': ['名称', '数量'], 'instruction': '逐件列出'}],
                      'instruction': '只提取明确内容'}
        endpoint = reverse('kb:tracker_field_design', args=[kb.slug])
        with patch('kb.tracker_field_design.invoke', return_value=suggestion) as model, \
                patch('kb.tracker.backfill_async'), self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            button = page.locator('[data-tracker-settings]')
            expect(button).to_have_count(1)
            expect(page.locator('.tracker-manage :is([data-new], [data-open-references], a[href="#trkConfigForm"])')).to_have_count(0)
            button.click()
            panel = page.locator('#trackerSettings')
            fields = panel.locator('#trackerFields')
            instruction = panel.locator('#trackerInstruction')
            expect(fields).to_have_value('型号')
            instruction.fill('按照型号整理所有材料')
            page.evaluate('window.sameSettings = true')
            for attempt in range(2):
                with page.expect_response(lambda r: r.request.method == 'POST' and endpoint in r.url) as design:
                    panel.locator('[data-design-fields]').click()
                response = design.value.json()
                self.assertTrue(response['ok'], response)
                self.assertIn(len(response['samples']), [2, 3])
                expect(fields).to_have_value('型号\n材料清单')
                expect(panel.locator('[data-sub-name]')).to_have_value('材料清单')
                hint = panel.locator('[data-sub-instruction]').input_value()
                self.assertIn('名称', hint)
                self.assertIn('数量', hint)
                self.assertIn('逐件列出', hint)
                if not attempt:
                    panel.locator('[data-design-undo]').click()
                    expect(fields).to_have_value('型号')
                    expect(instruction).to_have_value('按照型号整理所有材料')
                    expect(panel.locator('[data-sub-name]')).to_have_count(0)
            self.assertEqual(model.call_count, 2)
            fields.fill('型号\n材料清单\n供应商')
            instruction.fill('不要合并相同名称的物料')
            panel.locator('[data-config-tab="views"]').click()
            panel.locator('[data-new]').click()
            expect(panel.locator('[data-editor] [data-manual]')).to_be_visible()
            panel.locator('[data-config-tab="fields"]').click()
            expect(fields).to_have_value('型号\n材料清单\n供应商')
            self.assertTrue(page.evaluate('window.sameSettings'))
            with page.expect_navigation():
                panel.locator('#trkConfigForm [type=submit]').click()
            expect(panel.locator('[data-sub-labels]')).to_have_text('名称 · 数量')
        tracker.refresh_from_db()
        self.assertEqual(tracker.instruction, '不要合并相同名称的物料')
        self.assertEqual([f['label'] for f in tracker.fields], ['型号', '材料清单', '供应商'])
        detail = tracker.fields[1]
        self.assertEqual(detail['type'], 'subtable')
        self.assertEqual([c['label'] for c in detail['fields']], ['名称', '数量'])
        self.assertFalse(tracker.reference_config)

    def test_settings_keep_manual_reference_and_pdf_selection_separate_from_field_draft(self):
        kb = KnowledgeBase.objects.create(name='Inspection', slug='inspection', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label': 'Asset'}])
        source = KnowledgeBase.objects.create(name='Maintenance', slug='repair-library',
                                              visibility='individual', created_by=self.owner)
        Document.objects.create(kb=source, original_name='Schedule.txt', file_type='txt', status='completed',
                                md_content='Service every 10 days')
        with self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            page.locator('[data-tracker-settings]').click()
            panel = page.locator('#trackerSettings')
            panel.locator('#trackerFields').fill('Asset\nDraft')
            panel.locator('[data-config-tab="references"]').click()
            refs = panel.locator('[data-tracker-references]')
            refs.locator('[data-ref-options] button').filter(has_text=source.name).click()
            refs.locator('[data-ref-add-library]').click()
            refs.locator('.tr-source .tr-rule input').fill('Verify service interval')
            refs.locator('.tr-source .tr-mode select').select_option('text')
            refs.locator('[data-ref-pdf]').check()
            refs.locator('[data-ref-save]').click()
            expect(refs.locator('[data-ref-notice][data-saved]')).to_be_visible()
            panel.locator('[data-config-tab="fields"]').click()
            expect(panel.locator('#trackerFields')).to_have_value('Asset\nDraft')
            page.reload()
            page.locator('[data-tracker-settings]').click()
            expect(panel.locator('#trackerFields')).to_have_value('Asset')
            panel.locator('[data-config-tab="references"]').click()
            expect(refs.locator('[data-ref-pdf]')).to_be_checked()
            expect(refs.locator('.tr-source .tr-rule input')).to_have_value('Verify service interval')
        tracker.refresh_from_db()
        self.assertEqual(tracker.reference_config['libraries'], [str(source.pk)])
        self.assertEqual(tracker.reference_config['library_modes'], {str(source.pk): 'text'})
        self.assertTrue(tracker.reference_config['pdf_images'])
        self.assertEqual(tracker.fields, [{'label': 'Asset'}])

    def test_discover_columns_from_json_then_filter_details_and_edit_long_record(self):
        kb = KnowledgeBase.objects.create(name='Readings', slug='subtable-tracker', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        child = KnowledgeBase.objects.create(name='Files', slug='subtable-files', parent=kb)
        doc = Document.objects.create(kb=child, original_name='Meter.pdf', file_type='pdf', status='completed')
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'Day'}, {'label':'Readings'}])
        data = [{'Metric':f'Pump #{i}', 'Value':i} for i in range(85)]
        tracker.rows.create(document=doc, status='done', values={'Day':'2026-11-10', 'Readings':json.dumps(data)})
        with self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            page.locator('[data-tracker-settings]').click()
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

    def test_automated_library_opens_filters_and_edits_a_long_detail_without_reloading(self):
        from kb.models import KnowledgeFeed
        kb = KnowledgeBase.objects.create(name='Readings', slug='auto-readings', is_folder=True,
                                          category='business', visibility='individual', created_by=self.owner)
        child = KnowledgeBase.objects.create(name='Files', slug='readings-files', parent=kb)
        doc = Document.objects.create(kb=child, original_name='Meter.pdf', file_type='pdf', status='completed')
        KnowledgeFeed.objects.create(kb=kb, name=kb.name, created_by=self.owner,
                                     adapter_spec={'ingest_mode':'documents'})
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[
            {'label':'Day'}, {'label':'Readings', 'type':'subtable',
                              'fields':[{'label':'Metric','type':'text'}, {'label':'Value','type':'number'}]}])
        readings = [{'Metric':f'Pump #{i}', 'Value':i} for i in range(85)]
        tracker.rows.create(document=doc, status='done', values={'Day':'2026-11-10', 'Readings':json.dumps(readings)})
        with self.browser_page(reverse('kb:manage_detail', args=[kb.slug])) as page:
            page.evaluate('window.sameTracker = true')
            body = page.locator('#feedKbRowsBody')
            expect(page.locator('#feedKbError')).to_be_hidden()
            expect(page.locator('#feedKbFilterField option[value=Readings]')).to_have_count(0)
            expect(body).not_to_contain_text('Pump #84')
            body.locator('.trk-detail-open').click()
            dialog = page.locator('#trackerDetailDialog')
            expect(dialog.locator('th')).to_have_text(['Metric', 'Value'])
            expect(dialog.locator('tbody tr')).to_have_count(85)
            dialog.locator('input').fill('#84')
            expect(dialog.locator('tbody tr:visible')).to_have_count(1)
            expect(dialog.locator('tbody tr:visible td').last).to_have_text('84')
            dialog.locator('[data-detail-close]').click()
            body.locator('.fkd-expand').click()
            body.locator('.fkd-detail dl > div').filter(has_text='Readings').locator('.fkd-field-edit').click()
            editor = page.locator('#trackerCellValue')
            self.assertEqual(json.loads(editor.input_value()), readings)
            readings[-1]['Value'] = 400
            editor.fill(json.dumps(readings))
            with page.expect_response(lambda r: 'kind=rows' in r.url) as refreshed:
                page.locator('#trackerCellSave').click()
            self.assertEqual(refreshed.value.status, 200)
            body.locator('.trk-detail-open:visible').first.click()
            expect(dialog.locator('tbody tr').last.locator('td').last).to_have_text('400')
            self.assertTrue(page.evaluate('window.sameTracker'))

    def test_document_engine_registers_missing_documents_and_retries_single_and_selected_rows(self):
        from kb.models import FeedRecord, KnowledgeFeed
        kb = KnowledgeBase.objects.create(name='Articles', slug='article-engine', is_folder=True,
                                          category='business', visibility='individual', created_by=self.owner)
        feed = KnowledgeFeed.objects.create(kb=kb, name=kb.name, created_by=self.owner,
                                            adapter_spec={'ingest_mode':'documents'})
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'Topic'}])
        docs = []
        for key in ('A', 'B', 'C'):
            child = KnowledgeBase.objects.create(name=key, slug='article-' + key.lower(), parent=kb)
            doc = Document.objects.create(kb=child, original_name=key+'.md', file_type='md',
                                          md_content='Article ' + key, status='completed')
            FeedRecord.objects.create(feed=feed, kb=child, external_id=key, document=doc)
            docs.append(doc)
        for doc in docs[:2]:
            tracker.rows.create(document=doc, status='done', values={'Topic':'Tech'})
        with patch('kb.tracker.run_many_async') as batch, patch('kb.tracker.run_extraction_async') as single, \
             self.browser_page(reverse('kb:manage_detail', args=[kb.slug])) as page:
            page.evaluate('window.sameEngine = true')
            settings_button = page.locator('[data-tracker-settings]')
            settings_button.click()
            expect(page.locator('#trackerFields')).to_have_value('Topic')
            expect(page.locator('[data-design-fields]')).to_be_visible()
            expect(page.locator('[data-config-tab="references"]')).to_be_visible()
            settings_button.click()
            page.locator('.tracker-manage summary').click()
            with page.expect_response(lambda r: r.request.method == 'POST' and '/tracker/' in r.url):
                page.locator('#trkBackfill').click()
            batch.assert_called_once_with([docs[2].pk], tracker.pk)
            body = page.locator('#feedKbRowsBody')
            expect(body.locator('.fkd-expand')).to_have_count(3)
            body.locator('.fkd-expand').filter(has_text='A.md').click()
            with page.expect_response(lambda r: r.request.method == 'POST' and '/tracker/' in r.url):
                body.locator('.fkd-detail:visible .trk-retry').click()
            single.assert_called_once_with(docs[0].pk, tracker.pk)
            expect(body.locator('.fkd-row-select')).to_have_count(1)
            page.locator('#feedKbSelectLoaded').check()
            with page.expect_response(lambda r: r.request.method == 'POST' and '/tracker/' in r.url) as retry:
                page.locator('#feedKbRetrySelected').click()
            self.assertEqual(retry.value.json()['retried'], 1)
            single.assert_called_with(docs[1].pk, tracker.pk)
            expect(body.locator('.fkd-row-select')).to_have_count(0)
            self.assertTrue(page.evaluate('window.sameEngine'))

    def test_direct_feed_configure_backfill_and_retry_preserve_the_current_batch(self):
        from kb.models import FeedRun, FeedReportPlan, FeedReportDelivery, KnowledgeFeed
        kb = KnowledgeBase.objects.create(name='Alerts', slug='alert-engine', is_folder=True,
                                          category='business', visibility='individual', created_by=self.owner)
        feed = KnowledgeFeed.objects.create(kb=kb, name=kb.name, created_by=self.owner, mode='push',
                                            report_fields=['Message'])
        run = FeedRun.objects.create(feed=feed, status='completed', lease_token='test')
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[{'label':'Message'}])
        row = tracker.rows.create(feed=feed, feed_run=run, external_id='A1', status='done',
                                  values={'Message':'Disabled motor'})
        FeedReportPlan.objects.create(tracker=tracker, created_by=self.owner, enabled=True,
                                      spec={'digest': {'enabled': True}})
        home = reverse('kb:manage_detail', args=[kb.slug])
        with patch('kb.tracker._llm_invoke', side_effect=['{"Summary":"Stopped"}', '{"Summary":"Offline"}']), \
             self.browser_page(home) as page:
            body = page.locator('#feedKbRowsBody')
            expect(body).to_contain_text('Disabled motor')
            page.evaluate('window.sameEngine = true')
            expect(page.locator('[data-tracker-settings], [data-design-fields]')).to_have_count(0)
            page.locator('.tracker-manage summary').click()
            page.locator('[data-open-extraction]').click()
            page.locator('#trackerFields').fill('Message\nSummary')
            with page.expect_response(lambda r: 'kind=rows' in r.url):
                page.locator('#trkConfigForm [type=submit]').click()
            expect(page.locator('#feedKbRowsHead')).to_contain_text('Summary')
            page.locator('.tracker-manage summary').click()
            page.locator('#trkBackfill').click()
            expect(body).to_contain_text('Stopped', timeout=10000)
            page.locator('#feedKbSelectLoaded').check()
            page.locator('#feedKbRetrySelected').click()
            expect(body).to_contain_text('Offline', timeout=10000)
            expect(page.locator('#feedKbScope')).to_have_value('latest')
            self.assertTrue(page.evaluate('window.sameEngine'))
        row.refresh_from_db()
        self.assertEqual(row.values, {'Message':'Disabled motor', 'Summary':'Offline'})
        self.assertFalse(FeedReportDelivery.objects.exists())

    def test_direct_feed_with_only_subtables_allows_switching_between_details(self):
        from kb.models import FeedRun, KnowledgeFeed
        kb = KnowledgeBase.objects.create(name='Parts', slug='auto-parts', is_folder=True,
                                          category='business', visibility='individual', created_by=self.owner)
        feed = KnowledgeFeed.objects.create(kb=kb, name=kb.name, created_by=self.owner, mode='push')
        run = FeedRun.objects.create(feed=feed, status='completed', lease_token='test')
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[
            {'label':label, 'type':'subtable', 'fields':[{'label':'Name','type':'text'}]}
            for label in ('Parts','Suppliers')])
        tracker.rows.create(feed=feed, feed_run=run, external_id='A1', status='done',
                            values={'Parts':[{'Name':'Bolt'}], 'Suppliers':[{'Name':'Vendor'}]})
        with self.browser_page(reverse('kb:manage_detail', args=[kb.slug])) as page:
            dialog = page.locator('#trackerDetailDialog')
            for label, expected in [('Parts','Bolt'),('Suppliers','Vendor')]:
                page.locator('#feedKbRowsBody .trk-detail-open[title="' + label + '"]').click()
                expect(dialog.locator('td')).to_have_text(expected)
                expect(dialog.locator('h2')).to_have_text(label)
                dialog.locator('[data-detail-close]').click()
            expect(page.locator('#feedKbError')).to_be_hidden()

    def test_prompt_alone_updates_existing_table_without_resubmitting_schema(self):
        kb = KnowledgeBase.objects.create(name='Checks', slug='subtable-design', is_folder=True,
                                          visibility='individual', created_by=self.owner)
        columns = [{'label':'Item', 'type':'text'}, {'label':'Value', 'type':'number'}]
        tracker = KbTracker.objects.create(kb=kb, enabled=True, fields=[
            {'label':'Date'}, {'label':'Checks', 'type':'subtable', 'fields':columns, 'date_field':'Date'}])
        hint = 'Always include units.'
        with self.browser_page(reverse('kb:tracker', args=[kb.slug])) as page:
            page.locator('[data-tracker-settings]').click()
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

    def test_project_selection_retry_and_delete_only_remove_tracker_rows(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import connections
        from kb import archive, archive_tracker
        from kb.models import ArchivePolicy, ArchiveRecord

        kb = KnowledgeBase.objects.create(name="Projects", slug="projects", visibility="individual",
                                          created_by=self.owner)
        ArchivePolicy.objects.create(kb=kb, enabled=True, registry=True)
        for label in ("PAB", "Second"):
            doc = Document.objects.create(kb=kb, original_name=label + ".pdf", file_type="pdf", status="completed")
            record = ArchiveRecord.objects.create(document=doc, status="ready", kind="manual")
            record.projects.add(archive.project_for(kb, label))
        archive_tracker.sync(kb)
        tracker = KbTracker.objects.get(kb=kb)

        def complete_readings():
            try:
                return [archive_tracker.run_next() for _ in range(2)]
            finally:
                connections.close_all()

        with patch("kb.ingestion.start"), self.browser_page(reverse("kb:tracker", args=[kb.slug])) as page:
            page.set_viewport_size({"width": 1280, "height": 900})
            page.evaluate("window.sameTracker = true")
            page.locator(".trk-row-select").first.check()
            expect(page.locator("#trkSelectedCount")).to_contain_text("1")
            selected = int(page.locator(".trk-row-select:checked").input_value())
            with page.expect_response(lambda resp: resp.request.method == "POST" and "/tracker/" in resp.url) as retry:
                page.locator("#trkRetrySelected").click()
            self.assertEqual(retry.value.json()["retried"], 1)
            self.assertEqual(json.loads(parse_qs(retry.value.request.post_data)["row_ids"][0]), [selected])
            expect(page.locator(".trk-row-select:checked")).to_have_count(0)
            page.locator("#trkSelectPage").check()
            expect(page.locator(".trk-row-select:checked")).to_have_count(2)
            page.locator('[data-tracker-settings]').click()
            columns = ["文档名", "文档类型", "所属文件", "供应商", "摘要"]
            page.locator("[data-sub-instruction]").fill("，".join(columns) + "\n摘要30字以内")
            page.locator("#trkConfigForm [type=submit]").click()
            expect(page.locator("[data-sub-labels]")).to_have_text(" · ".join(columns))
            expect(page.locator(".trk-row-select:checked")).to_have_count(2)
            page.locator(".trk-row [data-detail-index]").first.click()
            dialog = page.locator("#trackerDetailDialog")
            expect(dialog.locator("th")).to_have_text(columns)
            dialog.locator("input").fill(".pdf")
            with (patch("kb.tracker._llm_invoke", return_value='{"归档文档":[{"摘要":"螺栓供货"}]}'),
                  ThreadPoolExecutor(max_workers=1) as pool):
                self.assertEqual(pool.submit(complete_readings).result(), [True, True])
            expect(dialog.locator("tbody")).to_contain_text("螺栓供货")
            expect(dialog.locator("input")).to_have_value(".pdf")
            dialog.locator("[data-detail-close]").click()
            page.locator("#trkDeleteSelected").click()
            expect(page.locator("dialog[open]")).to_contain_text("原文档")
            page.locator("dialog[open] button[value=ok]").click()
            expect(page.locator(".trk-row")).to_have_count(0)
            self.assertTrue(page.evaluate("window.sameTracker"))
        archive_tracker.sync(kb)
        self.assertFalse(tracker.rows.exists())
        self.assertEqual(ArchiveRecord.objects.filter(document__kb=kb, projects__isnull=False).count(), 2)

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
