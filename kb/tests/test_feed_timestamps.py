import io
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from kb import connector_agent, feed_reports, feed_timestamps
from kb.feeds import claim, execute
from kb.models import ConnectorDraft, Document, FeedRecord, KbTracker, KnowledgeBase, KnowledgeFeed, TrackerRow
from kb.tests.test_connector import FakeModel, call
from kb.tests.test_feeds import batch
from kb.tracker import run_extraction
from kb.tracker_analysis import analyze


class FeedTimestampTests(TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=Path(directory)))
        self.owner = get_user_model().objects.create_user('time-owner', is_staff=True)
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name='仪表', slug='event-times', created_by=self.owner,
                                              is_folder=True, category='business')
        self.feed = KnowledgeFeed.objects.create(kb=self.kb, name='仪表', created_by=self.owner, mode='push')
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': '设备时间'}, {'label': '读数'}])
        self.root = ConnectorDraft.objects.create(user=self.owner, feed=self.feed, kb=self.kb, status='enabled')
        self.url = reverse('kb:feed_kb_data', args=[self.kb.slug])

    def publish(self, raw=None, key='meter', updated_at=None):
        payload = batch(key=key)
        payload['items'][0]['fields'] = {'读数': '8'}
        if raw is not None:
            payload['items'][0]['fields']['设备时间'] = raw
        if updated_at:
            payload['items'][0]['updated_at'] = updated_at
        run, _ = claim(self.feed.pk, trigger='push', payload=payload)
        run = execute(run.pk)
        self.assertEqual(run.status, 'completed', run.error)
        return self.tracker.rows.get(feed_run=run) if self.feed.write_mode == 'append' else self.tracker.rows.get(feed=self.feed, external_id=key, feed_run=None)

    def draft(self, field='设备时间', history=True, fmt='YYYY/MM/DD HH:mm', source='auto'):
        job = ConnectorDraft.objects.create(user=self.owner, kb=self.kb, parent=self.root, feedback='调整时间戳')
        spec, preview = feed_timestamps.preview(job, field, source, fmt, 'Asia/Shanghai', '', history)
        job.status, job.spec, job.preview = 'ready', spec, preview
        job.save()
        return job

    def confirm(self, job):
        response = self.client.post(reverse('kb:connector_enable', args=[job.pk]), {}, content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.feed.refresh_from_db()

    def test_decision_and_backfill_from_task_editor_preserves_history_and_new_writes(self):
        first = self.publish('2022-02-28T18:15:00Z')
        second = self.publish('2021-04-30T09:20:00+08:00')
        invalid, missing = self.publish('unknown'), self.publish()
        other = KnowledgeFeed.objects.create(kb=self.kb, name='同库另一任务', created_by=self.owner)
        untouched = self.tracker.rows.create(feed=other, external_id='other', status='done', values={'设备时间':'2000-01-01'})
        state = self.client.get(reverse('kb:feed_state')).json()
        target = next(feed for feed in state['feeds'] if feed['id'] == str(self.feed.pk))
        self.assertIn('?feed=', target['ai_edit_url'])
        model = FakeModel([call('preview_feed_timestamp', {'field':'设备时间', 'output_format':'YYYY/MM/DD HH:mm',
                                                            'timezone_name':'Asia/Shanghai', 'update_history':True})])
        with patch('kb.collector_api.start_async', side_effect=connector_agent.run), patch('kb.agent._get_llm', return_value=model):
            response = self.client.post(reverse('kb:connector_refine', args=[self.root.pk]), {'feedback':'修正新老数据的时间戳'},
                                        content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        job = ConnectorDraft.objects.get(pk=response.json()['job']['id'])
        self.assertEqual(job.status, 'ready', job.error)
        self.assertEqual((job.preview['converted'], job.preview['invalid'], job.preview['missing']), (2, 1, 1))
        self.assertEqual(job.metrics['calls'], 1)
        self.assertIn('设备时间', str(model.messages[0][-1].content))
        self.assertFalse(self.tracker.rows.exclude(event_time_text=None).exists())
        self.assertEqual(self.feed.timestamp_rule, {})
        self.confirm(job)
        self.confirm(job)
        first.refresh_from_db()
        self.assertEqual(first.event_time_text, '2022/03/01 02:15')
        self.assertEqual(first.event_at, datetime(2022, 2, 28, 18, 15, tzinfo=timezone.utc))
        self.assertEqual(first.values['设备时间'], '2022-02-28T18:15:00Z')
        self.assertEqual(first.feed_run.started_at.date(), first.updated_at.date())
        second.refresh_from_db()
        self.assertEqual(second.event_time_text, '2021/04/30 09:20')
        for row in (invalid, missing):
            row.refresh_from_db()
            self.assertEqual(row.event_time_text, '')
            self.assertIsNone(row.event_at)
        untouched.refresh_from_db()
        self.assertIsNone(untouched.event_time_text)
        self.assertEqual(self.feed.runs.count(), 4)
        new = self.publish('2020-12-31')
        self.assertEqual(new.event_time_text, '2020/12/31 00:00')
        rows = self.client.get(self.url, {'scope':'history', 'from':'2022-03-01', 'to':'2022-03-01'}).json()
        self.assertEqual([(r['row_id'], r['record_time']) for r in rows['rows']], [(first.pk, '2022/03/01 02:15')])
        trend = self.client.get(self.url, {'kind':'trend', 'object_field':'$source_id', 'object_value':'meter',
            'period':'day', 'op':'count', 'from':'2022-03-01', 'to':'2022-03-01'}).json()
        self.assertEqual(trend['points'][0]['value'], 1, trend)
        self.assertEqual(analyze(first, '读数', start='2022-03-01', end='2022-03-02')['summary']['sample_count'], 1)
        page = self.client.get(reverse('kb:tracker', args=[self.kb.slug]), {'manage':1})
        self.assertContains(page, '2022/03/01 02:15')
        book = load_workbook(io.BytesIO(self.client.get(reverse('kb:tracker', args=[self.kb.slug]), {'xlsx': 1}).content))
        exported = list(book.active.values)
        self.assertIn('2022/03/01 02:15', [r[exported[0].index('记录时间')] for r in exported[1:]])
        spec = feed_reports.normalize({'columns':[{'field':'_record_time','label':'业务日期'}],
            'range':{'mode':'dates','start':'2022-03-01','end':'2022-03-01'}, 'schedule':{'mode':'manual'}}, self.feed)
        self.assertEqual(spec['range']['field'], '_record_time')
        self.assertEqual(feed_reports.table(self.feed, spec)[1], [{'业务日期':'2022/03/01 02:15'}])

    def test_future_only_and_source_cell_correction_then_reset(self):
        first = self.publish('2022-01-01')
        now = first.updated_at
        self.confirm(self.draft(history=False))
        first.refresh_from_db()
        self.assertIsNone(first.event_time_text)
        new = self.publish('2021/04/01')
        correction = self.client.post(reverse('kb:tracker',args=[self.kb.slug]), {
            'action':'cell_edit','row_id':new.pk,'field':'设备时间','value':'2024-02-29',
            'expected_updated_at':new.updated_at.isoformat()}, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(correction.status_code, 200, correction.content)
        new.refresh_from_db()
        self.assertEqual(new.event_time_text, '2024/02/29 00:00')
        self.confirm(self.draft(field=''))
        new.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((self.feed.timestamp_rule, new.event_at, new.event_time_text, first.updated_at), ({}, None, None, now))

    def test_preview_owner_stale_approval_and_newly_hidden_field(self):
        row = self.publish('2021-03-02')
        stale = self.draft(fmt='DD.MM.YYYY')
        self.confirm(self.draft(fmt='yyyy/MM/dd'))
        response = self.client.post(reverse('kb:connector_enable', args=[stale.pk]), {}, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.kb.active_fields = ['读数']
        self.kb.save(update_fields=['active_fields'])
        preview = self.client.get(reverse('kb:connector_status', args=[stale.pk])).json()['job']
        self.assertNotIn('2021-03-02', str(preview))
        rows = self.client.get(self.url, {'scope':'history', 'from':'2021-03-02', 'to':'2021-03-02'}).json()
        self.assertEqual(rows['total_matched'], 0)
        updated = self.client.get(self.url, {'scope':'history'}).json()['rows'][0]
        self.assertNotIn('record_time', updated)
        with self.assertRaisesMessage(ValueError, '可见'):
            self.draft()
        attacker = get_user_model().objects.create_user('other-owner', is_staff=True)
        wrong = ConnectorDraft.objects.create(kb=self.kb, user=attacker, feed=self.feed, status='enabled')
        with self.assertRaisesMessage(ValueError, '创建者'):
            feed_timestamps.source_for(wrong)
        row.refresh_from_db()
        self.assertEqual(row.event_time_text, '2021/03/02')

    def test_upsert_new_upstream_time_even_if_source_body_is_unchanged(self):
        self.feed.write_mode='upsert'
        self.feed.save(update_fields=['write_mode'])
        original = self.publish(key='key', updated_at='2020-01-01T00:00:00Z')
        self.confirm(self.draft(field='更新时间', history=False))
        same = self.publish(key='key', updated_at='2020-01-01T00:00:00Z')
        self.assertIsNone(same.event_at)
        changed = self.publish(key='key', updated_at='2021-01-02T00:00:00Z')
        self.assertEqual(changed.pk, original.pk)
        self.assertEqual(changed.event_time_text, '2021/01/02 08:00')
        self.assertEqual(changed.values['更新时间'], '2021-01-02T00:00:00Z')
        self.confirm(self.draft(field='', history=False))
        changed.refresh_from_db()
        self.assertEqual(changed.event_time_text, '2021/01/02 08:00')
        refreshed = self.publish(key='key', updated_at='2021-01-03T00:00:00Z')
        self.assertIsNone(refreshed.event_time_text)

    def test_document_history_and_new_extractions_use_each_documents_values(self):
        self.feed.adapter_spec={'ingest_mode':'documents'}
        self.feed.save(update_fields=['adapter_spec'])
        child = KnowledgeBase.objects.create(parent=self.kb, name='版本', slug='meter-versions')
        old = Document.objects.create(kb=child, original_name='old.md', status='superseded')
        new = Document.objects.create(kb=child, original_name='new.md', file_type='md', status='completed', md_content='日期 2020-01-02')
        FeedRecord.objects.create(feed=self.feed, external_id='device', kb=child, document=new)
        saved = self.tracker.rows.create(document=old, status='done', values={'设备时间':'2019-01-01'})
        self.confirm(self.draft())
        saved.refresh_from_db()
        self.assertEqual(saved.event_time_text, '2019/01/01 00:00')
        with patch('kb.tracker._llm_invoke',return_value=json.dumps({'设备时间':'2020-01-02','读数':'8'})):
            self.assertTrue(run_extraction(new.pk, self.tracker.pk))
        fresh = self.tracker.rows.get(document=new)
        self.assertEqual(fresh.event_time_text, '2020/01/02 00:00')

    def test_formats_time_zones_and_unparseable_values(self):
        def converted(raw, source, output, source_zone='Asia/Shanghai'):
            rule = feed_timestamps.normalize(self.feed, '设备时间', source, output, 'Asia/Shanghai', source_zone)
            return feed_timestamps.time_values({'设备时间':raw}, rule)['event_time_text']
        self.assertEqual(converted('946684800123','unix_ms','YYYY-MM-DD HH:mm:ss.SSSZ'), '2000-01-01 08:00:00.123+08:00')
        self.assertEqual(converted('31.12.2020 19:00','DD.MM.YYYY HH:mm','YYYY年MM月DD日 HH:mm','America/New_York'), '2021年01月01日 08:00')
        self.assertEqual(converted('1609459200','auto','%Y/%m/%d'), '2021/01/01')
        self.assertEqual(converted('2024年2月9日 23:40','auto','yyyy/MM/dd'), '2024/02/09')
        self.assertEqual(converted('31/12/2023','auto','YYYY-MM-DD'), '2023-12-31')
        self.assertEqual(converted('01/02/2024','auto','YYYY-MM-DD'), '')
        self.assertEqual(converted('1e9999999','unix_s','YYYY-MM-DD'), '')
        self.assertEqual(converted('2024-02-30','iso','YYYY-MM-DD'), '')
        self.assertEqual(converted('2024-11-03T01:30','iso','YYYY-MM-DD','America/New_York'), '')
        with self.assertRaises(ValueError):
            feed_timestamps.normalize(self.feed, '设备时间', 'auto', '%f' * 32)
        with self.assertRaises(ValueError):
            feed_timestamps.normalize(self.feed, '设备时间', 'auto', '%Q')
        with self.assertRaises(ValueError):
            feed_timestamps.normalize(self.feed, '设备时间', 'auto', 'yyyy-MM-dd', 'Unknown/Bad')
