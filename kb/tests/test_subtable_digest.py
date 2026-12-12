import json
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from kb import digest_design, digest_libraries, feed_reports
from kb.models import Document, FeedReportPlan, KbTracker, KnowledgeBase
from kb.report_sources import TrackerReportScope, plan_source, scope_accessible
from kb.tracker_query import TrackerQuery


class SubtableDigestTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('detail-digest')
        self.kb = KnowledgeBase.objects.create(name='监测', slug='monitors', category='business',
                                               is_folder=True, created_by=self.user)
        self.schema = {'label': '指标', 'type': 'subtable', 'date_field': '日期', 'fields': [
            {'label': '指标名称', 'type': 'text'}, {'label': '数值', 'type': 'number'},
            {'label': '单位', 'type': 'text'}, {'label': '备注', 'type': 'text'}]}
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True,
                                               fields=[{'label': '日期'}, self.schema])
        self.rows = [
            {'指标名称': '水温', '数值': 12, '单位': '°C', '备注': '明细备注', '隐藏': '未登记列'},
            {'指标名称': '水温', '数值': 14, '单位': '°C'},
            {'指标名称': '水温', '数值': 42, '单位': '°F'},
            {'指标名称': '室温', '数值': 0, '单位': '°C'},
            {'指标名称': '室温', '数值': '<1', '单位': '°C'},
        ]
        self.row = self.tracker.rows.create(status='done', values={'日期': '2026-07-12',
                                            '指标': json.dumps(self.rows, ensure_ascii=False)})
        self.tracker.rows.create(status='proposed', values={'指标': json.dumps([{'指标名称': '待确认'}])})

    def block(self, totals=False, verify=False):
        at = timezone.now()
        return digest_libraries._tracker_block(
            TrackerQuery(lambda kb: kb.pk == self.kb.pk), self.tracker, self.user, at-timedelta(days=3), at,
            {'tracker_window': 'added', 'totals_only': totals}, verify_only=verify)

    def test_compact_details_and_replay_use_the_same_scope_and_schema(self):
        metadata = digest_design.source_metadata(self.user, [self.kb], {})
        self.assertEqual(metadata[0]['subtables']['指标'], ['指标名称', '数值', '单位', '备注'])
        block, manifest = self.block()
        self.assertEqual(block['count'], 1)
        schema = block['subtables']['指标']
        self.assertEqual((schema['count'], schema['date_field']), (5, '日期'))
        self.assertEqual(block['rows'][0][2][0], ['水温', 12, '°C', '明细备注'])
        self.assertNotIn('未登记列', str(block))
        self.assertEqual(manifest, self.block(verify=True)[1])
        self.schema['fields'].pop()
        self.tracker.save(update_fields=['fields'])
        self.assertNotEqual(manifest, self.block(verify=True)[1])

    def test_totals_only_separates_items_and_units_without_raw_text(self):
        block, _ = self.block(totals=True)
        self.assertNotIn('rows', block)
        self.assertNotIn('明细备注', str(block))
        groups = {(g['keys']['指标名称'], g['keys']['单位']): g['numeric_statistics']['数值']
                  for g in block['subtables']['指标']['groups']}
        self.assertEqual(groups[('水温', '°C')]['avg'], '13')
        self.assertEqual(groups[('水温', '°F')]['sum'], '42')
        self.assertEqual(groups[('室温', '°C')]['count'], 1)
        self.assertEqual(groups[('室温', '°C')]['non_numeric'], 1)
        self.assertEqual(groups[('室温', '°C')]['min'], '0')

    def test_hidden_fields_documents_and_out_of_range_rows_do_not_enter_details(self):
        child = KnowledgeBase.objects.create(name='采集文件', slug='instruments', parent=self.kb,
                                             active_fields=['日期'], created_by=self.user)
        doc = Document.objects.create(kb=child, original_name='data.pdf', status='completed')
        self.tracker.rows.create(document=doc, values=self.row.values, status='done')
        self.tracker.rows.filter(pk=self.row.pk).update(created_at=timezone.now()-timedelta(days=5))
        self.assertEqual(self.block()[0]['subtables']['指标']['count'], 0)
        self.kb.active_fields = ['日期']
        self.kb.save(update_fields=['active_fields'])
        self.assertNotIn('subtables', self.block()[0])

    def delivery(self):
        source = plan_source(FeedReportPlan.objects.create(tracker=self.tracker, created_by=self.user))
        spec = {'subtable': '指标', 'range': {'mode': 'dates', 'start': '2026-07-12', 'end': '2026-07-12'},
                'columns': [{'label': k, 'field': k} for k in ('日期', '指标名称', '数值', '单位')],
                'filters': [{'field': '指标名称', 'op': 'eq', 'value': '水温'},
                            {'field': '单位', 'op': 'eq', 'value': '°C'}],
                'digest': {'enabled': True}, 'schedule': {'mode': 'manual'}}
        return source, feed_reports.normalize(spec, source)

    def test_delivery_replays_subtable_inherited_dates_and_permissions(self):
        source, spec = self.delivery()
        self.assertEqual(spec['range']['field'], '日期')
        self.assertEqual(spec['subtable'], '指标')
        scope = TrackerReportScope(source)
        headers, rows = feed_reports.table(source, spec, tracker_scope=scope)
        self.assertEqual(headers, ['日期', '指标名称', '数值', '单位'])
        self.assertEqual([r['数值'] for r in rows], [12, 14])
        snapshot = scope.snapshot(spec)
        self.assertTrue(scope_accessible(source, snapshot))
        spec['range']['end'] = spec['range']['start'] = '2026-07-13'
        self.assertEqual(feed_reports.table(source, spec, allow_empty=True)[1], [])
        self.kb.active_fields = ['日期']
        self.kb.save(update_fields=['active_fields'])
        self.assertFalse(scope_accessible(source, snapshot))
        with self.assertRaisesRegex(ValueError, '子表'):
            feed_reports.table(source, spec)

    def test_delivery_refuses_mixed_unit_aggregates_and_invalid_source_combinations(self):
        source, spec = self.delivery()
        spec['filters'] = spec['filters'][:1]
        spec['aggregates'] = [{'op': 'avg', 'field': '数值', 'label': '均值'}]
        with self.assertRaisesRegex(ValueError, '单位'):
            feed_reports.table(source, spec)
        spec['group_by'] = ['单位']
        self.assertEqual(feed_reports.table(source, spec)[1],
                         [{'单位': '°C', '均值': 13}, {'单位': '°F', '均值': 42}])
        with self.assertRaisesRegex(ValueError, '子表'):
            feed_reports.normalize({**spec, 'documents': {}}, source)
        with self.assertRaisesRegex(ValueError, '子表'):
            feed_reports.normalize({**spec, 'subtable': '未知'}, source)
