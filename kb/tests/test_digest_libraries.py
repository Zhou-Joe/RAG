import json
import uuid
from datetime import timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from kb import access, feed_reports
from kb.digest_libraries import DOC_FIELDS, RUN_TIME
from kb.kb_links import graph_state
from kb.models import (Document, FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeBaseLink,
                       TrackerSheet, TrackerSheetEntry, TrackerSheetSource)
from kb.tracker_query import TrackerQuery


class DigestLibrariesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('analyst')
        self.other = get_user_model().objects.create_user('data-owner')
        self.client.force_login(self.user)
        self.sales = KnowledgeBase.objects.create(slug='sales', name='销售', category='business', created_by=self.other)
        self.tracker = KbTracker.objects.create(kb=self.sales, enabled=True, fields=[{'label': '金额'}, {'label': '备注'}])
        self.docs = KnowledgeBase.objects.create(slug='contracts', name='合同', is_folder=True,
            visibility='individual', created_by=self.user)
        self.child = KnowledgeBase.objects.create(slug='contract-a', name='合同原件', parent=self.docs)
        self.index = reverse('kb:digest_libraries')
        self.form = {'token': str(uuid.uuid4()), 'libraries': [self.sales.pk, self.docs.pk], 'name': '履约日报',
                     'fields': '项目，差额', 'instructions': '对比销售额和合同额，按项目计算差额',
                     'days': '3', 'frequency': '* * *', 'clock': '08:30', 'zone': 'Asia/Shanghai'}

    def create(self, **changes):
        response = self.client.post(self.index, {**self.form, **changes})
        self.assertEqual(response.status_code, 302)
        return FeedReportPlan.objects.select_related('tracker__kb', 'created_by').get(pk=self.form['token'])

    def row(self, amount):
        return self.tracker.rows.create(values={'金额': amount, '备注': '敏感备注'}, status='done')

    def test_create_private_tracker_once_graph_and_normal_navigation(self):
        self.assertFalse(access.can_manage_kb(self.user, self.sales))
        plan = self.create()
        self.create()
        self.assertEqual(FeedReportPlan.objects.count(), 1)
        target = plan.tracker.kb
        self.assertEqual((target.visibility, target.created_by, plan.tracker.enabled), ('individual', self.user, True))
        self.assertEqual(plan.cron, '30 8 * * *')
        edges = graph_state(self.user)['links']
        self.assertEqual({(e['left'], e['right']) for e in edges}, {(target.slug, 'sales'), (target.slug, 'contracts')})
        self.assertTrue(all(e['kind'] == 'depends_on' and e['basis'] == 'digest' and not e['can_edit'] for e in edges))
        self.assertEqual(graph_state(self.other)['links'], [])
        own_edge = next(e for e in edges if e['right'] == 'contracts')
        self.assertEqual(own_edge['plan_url'], reverse('kb:digest_library_plan', args=[plan.pk]))
        api = reverse('kb:graph_connections')
        for payload in ({'action': 'delete', 'id': own_edge['id']},
                        {'action': 'save', 'left': target.slug, 'right': 'contracts', 'kind': 'related'}):
            self.assertEqual(self.client.post(api, payload, content_type='application/json').status_code, 409)
        self.assertContains(self.client.get(reverse('kb:digest_start')), self.index)
        self.assertContains(self.client.get(reverse('kb:digest_design_new')), self.docs.name)
        self.assertNotContains(self.client.get(self.index), '创建结果库并启用计划')
        url = reverse('kb:digest_library_plan', args=[plan.pk])
        self.assertContains(self.client.get(url), '暂无运行记录')
        self.assertRedirects(self.client.get(reverse('kb:manage_detail', args=[target.slug])),
                             reverse('kb:tracker', args=[target.slug]), fetch_redirect_response=False)
        tracker_page = self.client.get(reverse('kb:tracker', args=[target.slug]))
        self.assertContains(tracker_page, url)
        manage = reverse('kb:manage_detail', args=[target.slug]) + '?view=documents&amp;manage=1'
        self.assertContains(tracker_page, manage)
        self.assertContains(self.client.get(url), manage)
        form = self.client.get(reverse('kb:manage_detail', args=[target.slug]), {'view':'documents','manage':'1'})
        self.assertContains(form, 'data-open-management')
        self.assertNotContains(form, 'name="access_level"')
        normal = reverse('kb:tracker_delivery', args=[target.slug])
        self.assertEqual(self.client.get(normal, {'plan': plan.pk}).status_code, 404)
        self.assertEqual(self.client.post(reverse('kb:tracker_delivery_delete', args=[target.slug, plan.pk])).status_code, 404)
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        with self.assertRaisesMessage(ValueError, '个人知识库'):
            access.set_access(target, self.user, 'general')
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse('kb:tracker', args=[target.slug])).status_code, 404)

    def test_invalid_inputs_do_not_create_partial_kbs(self):
        secret = KnowledgeBase.objects.create(name='保密', slug='secret', created_by=self.other, visibility='individual')
        self.assertNotContains(self.client.get(self.index), secret.name)
        for changes in [{'libraries': [self.sales.pk]}, {'libraries': [self.sales.pk, secret.pk]},
                        {'fields': '差额,差额'}, {'zone': 'missing/zone'}, {'fields': RUN_TIME}]:
            with self.subTest(changes=changes):
                self.assertTrue(self.client.post(self.index, {**self.form, **changes}).context['form'].errors)
        self.assertEqual(KnowledgeBase.objects.count(), 4)
        self.assertFalse(FeedReportPlan.objects.exists())
        self.assertFalse(KnowledgeBaseLink.objects.exists())

    def test_scheduler_reads_projected_rows_and_grounded_docs_then_writes_queryable_numbers(self):
        self.sales.active_fields = ['金额']
        self.sales.save()
        doc = Document.objects.create(kb=self.child, original_name='contract.pdf', status='completed', md_content='A 合同额为 9 元')
        self.row(12)
        old = self.row(999)
        self.tracker.rows.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=12))
        future = self.row(888)
        self.tracker.rows.filter(pk=future.pk).update(created_at=timezone.now() + timedelta(days=2))
        plan = self.create()
        due = timezone.now()
        FeedReportPlan.objects.filter(pk=plan.pk).update(next_run_at=due)
        def extract(prompt, data, *, max_tokens, timeout):
            self.assertEqual((max_tokens, timeout), (settings.DIGEST_MAX_OUTPUT_TOKENS, 180))
            self.assertIn(doc.md_content, data['document'])
            return {'rows': [{'values': dict(zip(DOC_FIELDS, ['A', '合同额', 9, '元'])), 'source_line': 1}]}
        def analyze(messages, *, structured_rows):
            self.assertTrue(structured_rows)
            payload = json.loads(messages[-1]['content'])
            tracker = next(s for s in payload['sources'] if s['kind'] == 'tracker')
            self.assertEqual(tracker['count'], 1)
            self.assertEqual(tracker['rows'][0][1:], [12])
            self.assertEqual(tracker['numeric_statistics']['金额']['sum'], '12')
            self.assertNotIn('敏感备注', messages[-1]['content'])
            document = next(s for s in payload['sources'] if s['kind'] == 'documents')
            self.assertEqual(document['rows'][0][2:], ['A', '合同额', 9, '元'])
            return '{"rows":[{"项目":"A","差额":3}]}', 'fixture'
        with patch('kb.report_documents.invoke', side_effect=extract), patch('kb.digest_libraries.infer_digest', side_effect=analyze) as model:
            result = feed_reports.run_due(due)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0].status, 'accepted', result[0].error)
            self.assertEqual(feed_reports.run_due(due), [])
            feed_reports.send(plan, delivery=result[0], as_of=due)
            model.assert_called_once()
        row = plan.tracker.rows.get()
        self.assertEqual((row.values['差额'], row.event_at), (3, due))
        self.assertEqual(row.values[RUN_TIME], due.astimezone(ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds'))
        service = TrackerQuery(lambda kb: access.kb_accessible(self.user, kb), source_libraries=KnowledgeBase.objects.filter(access.kb_q(self.user)))
        answer = json.loads(service.call('lookup', kb_slug=plan.tracker.kb.slug, metrics=[{'op': 'sum', 'field': '差额', 'as': '总差额'}]))
        self.assertEqual(answer['groups'][0]['metrics']['总差额'], 3)
        summary = self.client.get(reverse('kb:kb_analysis_data', args=[plan.tracker.kb.slug]),
                                  {'kind':'summary', 'op':'sum', 'measure':'差额'}).json()
        self.assertEqual(summary['groups'][0]['metrics']['value'], 3)
        self.assertContains(self.client.get(reverse('kb:digest_library_plan', args=[plan.pk])), '已写入')

    def test_current_designed_document_sheet_with_different_grain_wins_over_original(self):
        self.row(999)
        doc = Document.objects.create(kb=self.sales, original_name='汇总.pdf', status='completed')
        definition = {'name': '项目明细', 'source': 'documents', 'fields': [{'label': '项目', 'type': 'text'}],
                      'view': {'kind': 'detail', 'rows': [], 'column': '', 'measures': []}}
        sheet = TrackerSheet.objects.create(tracker=self.tracker, definition=definition)
        source = TrackerSheetSource.objects.create(sheet=sheet, document=doc, status='ready')
        TrackerSheetEntry.objects.create(source=source, position=1, values={'项目': '当前设计表的数据'})
        plan = self.create()
        with patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[]}', 'fixture')) as model:
            run = feed_reports.send(plan)
        self.assertEqual(run.status, 'skipped', run.error)
        payload = json.loads(model.call_args.args[0][-1]['content'])
        table = next(s for s in payload['sources'] if s['kind'] == 'tracker')
        self.assertEqual(table['fields'], ['项目'])
        self.assertEqual(table['rows'][0][1:], ['当前设计表的数据'])

    def test_source_hidden_or_deleted_and_failed_model_never_partially_append(self):
        self.row(12)
        plan = self.create()
        def hide_field(*args, **kwargs):
            KnowledgeBase.objects.filter(pk=self.sales.pk).update(active_fields=['备注'])
            return '{"rows":[{"项目":"A","差额":3}]}', 'fixture'
        with patch('kb.digest_libraries.infer_digest', side_effect=hide_field):
            run = feed_reports.send(plan)
            self.assertEqual(run.status, 'failed')
            self.assertIn('来源', run.error)
        with patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[{"项目":"A","差额":3},{"错列":1}]}', 'fixture')):
            self.assertEqual(feed_reports.send(plan).status, 'failed')
        self.sales.delete()
        with patch('kb.digest_libraries.infer_digest') as model:
            run = feed_reports.send(plan)
            self.assertEqual(run.status, 'failed')
            model.assert_not_called()
        self.assertEqual(plan.tracker.rows.count(), 0)

    def test_full_snapshot_totals_follow_live_output_schema_and_keep_zero_visible(self):
        row = self.row(7)
        self.tracker.rows.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(days=50))
        plan = self.create(totals_only='on', tracker_window='all')
        plan.tracker.fields = [{'label': RUN_TIME}, {'label': '净变化'}]
        plan.tracker.save(update_fields=['fields'])
        with patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[{"净变化":0}]}', 'fixture')) as model:
            run = feed_reports.send(plan)
        self.assertEqual(run.status, 'accepted', run.error)
        payload = json.loads(model.call_args.args[0][-1]['content'])
        tracker = next(s for s in payload['sources'] if s['kind'] == 'tracker')
        self.assertNotIn('rows', tracker)
        self.assertEqual(tracker['numeric_statistics']['金额']['sum'], '7')
        self.assertEqual(payload['output_columns'], ['净变化'])
        display = self.client.get(reverse('kb:tracker', args=[plan.tracker.kb.slug]))
        self.assertContains(display, '净变化：0')
        self.assertContains(display, 'Digest ·')
        self.assertNotContains(display, 'class="btn sm outline trk-retry"')

    def test_upserted_old_records_use_the_selected_modification_window(self):
        edited, stale = self.row(12), self.row(98)
        old = timezone.now() - timedelta(days=50)
        self.tracker.rows.filter(pk__in=[edited.pk, stale.pk]).update(created_at=old)
        self.tracker.rows.filter(pk=stale.pk).update(updated_at=old)
        plan = self.create(tracker_window='updated')
        with patch('kb.digest_libraries.infer_digest', return_value=('{"rows":[]}', 'fixture')) as model:
            run = feed_reports.send(plan)
        self.assertEqual(run.status, 'skipped', run.error)
        payload = json.loads(model.call_args.args[0][-1]['content'])
        tracker = next(s for s in payload['sources'] if s['kind'] == 'tracker')
        self.assertEqual(tracker['count'], 1)
        self.assertEqual(tracker['rows'][0][1], 12)

    def test_empty_window_settings_manual_queue_and_pause(self):
        plan = self.create(totals_only='on')
        url = reverse('kb:digest_library_plan', args=[plan.pk])
        with patch('kb.digest_libraries.infer_digest') as model:
            run = feed_reports.send(plan)
            self.assertEqual(run.status, 'skipped', run.error)
            model.assert_not_called()
        token = str(uuid.uuid4())
        for _ in range(2):
            self.assertEqual(self.client.post(url, {'action': 'run', 'token': token}).status_code, 302)
        queued = plan.deliveries.get(status='pending')
        self.client.post(url, {'action': 'pause'})
        self.assertEqual(feed_reports.run_due()[0].status, 'failed')
        queued.refresh_from_db()
        self.assertEqual(queued.status, 'failed')
        self.client.post(url, {**self.form, 'action': 'settings', 'clock': '09:15', 'frequency': '* * mon', 'days': 9})
        self.client.post(url, {'action': 'resume'})
        plan.refresh_from_db()
        self.assertEqual((plan.cron, plan.spec['days'], plan.enabled), ('15 9 * * mon', 9, True))
        self.assertIsNotNone(plan.next_run_at)
