from __future__ import annotations

"""来源核对：数据没变就不再重读。数据库自己在每次写入时给计数加一，核对只看计数；读权限每次重新判定；
索引没被写，一篇文档的切片只读一次。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone as django_timezone

from kb import keyword_index, tracker_counters, tracker_query
from kb.models import (Document, KbTracker, KnowledgeBase, TrackerChange, TrackerItem, TrackerRow, TrackerSheet, TrackerSheetEntry,
                       TrackerSheetSource)
from kb.publication import digest, visible_citations
from kb.tracker_query import TrackerQuery, encode, reader, validate_snapshot


def library(owner, slug):
    return KnowledgeBase.objects.create(name=slug, slug=slug, visibility='individual', created_by=owner)


def counter(name):
    return dict(tracker_counters.versions([name])).get(name)


class CounterTests(TestCase):
    """Every way of writing raises the counter of the table that was written."""
    def setUp(self):
        self.user = get_user_model().objects.create_user('counter-reader')
        self.kb = library(self.user, 'counter-lib')
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': '项目名称'}, {'label': '次数'}])
        self.name = f't{self.tracker.pk}'

    def test_every_way_of_writing_a_row_raises_the_counter(self):
        self.assertEqual(counter(self.name), 1)  # a new table changes a question about its folder
        row = TrackerRow.objects.create(tracker=self.tracker, status='done', values={'项目名称': '泵', '次数': 1})
        self.assertEqual(counter(self.name), 2)
        TrackerRow.objects.filter(pk=row.pk).update(values={'项目名称': '阀', '次数': 2})  # does not touch the update time
        self.assertEqual(counter(self.name), 3)
        more = TrackerRow.objects.bulk_create([TrackerRow(tracker=self.tracker, status='done', values={'项目名称': f'设备{n}', '次数': n})
                                               for n in range(3)])
        self.assertEqual(counter(self.name), 6)
        for item in more:
            item.values = {'项目名称': '改过', '次数': 9}
        TrackerRow.objects.bulk_update(more, ['values'])
        self.assertEqual(counter(self.name), 9)
        row.refresh_from_db()
        row.report_number = 2
        row.save()
        self.assertEqual(counter(self.name), 10)
        row.delete()
        self.assertEqual(counter(self.name), 11)
        # Rows of another table are not a change to this one.
        elsewhere = KbTracker.objects.create(kb=library(self.user, 'counter-other'), enabled=True, fields=[{'label': '项目名称'}])
        TrackerRow.objects.create(tracker=elsewhere, status='done', values={'项目名称': '别处'})
        self.assertEqual(counter(self.name), 11)

    def test_what_a_row_is_read_from_is_counted_too(self):
        document = Document.objects.create(kb=self.kb, original_name='报告.pdf', file_type='pdf', status='completed')
        TrackerRow.objects.create(tracker=self.tracker, document=document, status='done', values={'项目名称': '泵'})
        start = counter(self.name)
        Document.objects.filter(pk=document.pk).update(error_msg='not a title')  # nothing a row is read from
        self.assertEqual(counter(self.name), start)
        Document.objects.filter(pk=document.pk).update(original_name='改名.pdf')
        self.assertEqual(counter(self.name), start + 1)
        Document.objects.filter(pk=document.pk).update(status='disabled')
        self.assertEqual(counter(self.name), start + 2)
        self.kb.name = '改个名字'  # a name no row is read from
        self.kb.save()
        self.assertEqual(counter(self.name), start + 2)

    def test_a_change_to_who_may_read_a_library_is_seen_by_every_table(self):
        from accounts.models import Department
        start = counter(self.name)
        self.kb.visibility = 'shared'
        self.kb.save(update_fields=['visibility'])
        self.assertEqual(counter(self.name), start + 1)
        self.kb.shared_departments.add(Department.objects.create(name='质检部'))
        self.assertEqual(counter(self.name), start + 2)
        self.kb.doc_count = 3  # nothing a row is read from
        self.kb.save(update_fields=['doc_count'])
        self.assertEqual(counter(self.name), start + 2)

    def test_inside_a_transaction_no_answer_is_kept(self):
        # A test of this class runs inside one, on a database that is not a file: nothing is kept or reused.
        ask = lambda: TrackerQuery(lambda knowledge: True, memo=('t', reader(self.user))).lookup(kb_slug=self.kb.slug)
        before = tracker_query.check_report()
        ask()
        ask()
        after = tracker_query.check_report()
        self.assertEqual((after['kept'], after['hit'], after['replayed']), (before['kept'], before['hit'], before['replayed']))


class CheckedAnswerTests(TransactionTestCase):
    """A question asked again by the same reader gets the answer of last time, until anything it reads changes.

    Outside a transaction, as in the application: these tests commit.
    """
    def setUp(self):
        tracker_query.forget_answers()
        self.user = get_user_model().objects.create_user('answer-reader')
        self.kb = library(self.user, 'answer-lib')
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': '项目名称'}, {'label': '次数'}])
        self.document = Document.objects.create(kb=self.kb, original_name='报告.pdf', file_type='pdf', status='completed')
        self.rows = [TrackerRow.objects.create(tracker=self.tracker, status='done', document=self.document if n == 0 else None,
                                               event_time_text='2024-01-05', event_time_rule={'field': '次数'},
                                               event_at=django_timezone.now(), values={'项目名称': f'设备{n}', '次数': n})
                     for n in range(6)]

    def ask(self, **params):
        return TrackerQuery(lambda knowledge: True, memo=('t', reader(self.user))).lookup(kb_slug=self.kb.slug, **params)

    def test_a_question_asked_again_is_answered_from_last_time(self):
        with CaptureQueriesContext(connection) as first:
            answer = self.ask(query='设备')
        with CaptureQueriesContext(connection) as again:
            repeated = self.ask(query='设备')
        self.assertEqual((answer['total_matched'], encode(repeated) == encode(answer)), (6, True))
        self.assertTrue(any('"kb_trackerrow"' in query['sql'] for query in first.captured_queries))
        self.assertFalse(any('"kb_trackerrow"' in query['sql'] for query in again.captured_queries))
        hits, replayed = tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed']
        self.ask(query='设备')
        self.assertEqual((tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed']), (hits + 1, replayed))

    def test_any_change_makes_the_question_read_again(self):
        before = self.ask()
        TrackerRow.objects.filter(pk=self.rows[0].pk).update(values={'项目名称': '改过的设备', '次数': 1})  # no update time
        after = self.ask()
        self.assertIn('改过的设备', encode(after))
        self.assertNotEqual(encode(after), encode(before))
        TrackerRow.objects.bulk_create([TrackerRow(tracker=self.tracker, status='done', values={'项目名称': '新设备', '次数': 7})])
        self.assertEqual(self.ask()['total_matched'], 7)
        Document.objects.filter(pk=self.document.pk).update(original_name='改名.pdf')
        self.assertIn('改名.pdf', encode(self.ask()))
        self.tracker.fields = [{'label': '次数'}]
        self.tracker.save()
        self.assertEqual(self.ask()['columns'], ['次数'])

    def test_losing_the_library_is_seen_before_any_answer_is_reused(self):
        def ask(user):
            service = TrackerQuery(lambda knowledge: knowledge.created_by_id == user.pk,
                                   source_libraries=KnowledgeBase.objects.filter(Q(created_by_id=user.pk)), memo=('t', reader(user)))
            return service.lookup(kb_slug=self.kb.slug)

        self.assertEqual(ask(self.user)['total_matched'], 6)
        ask(self.user)
        self.kb.created_by = get_user_model().objects.create_user('someone-else')
        self.kb.save()
        with self.assertRaises(ValueError):
            ask(self.user)

    def test_a_snapshot_is_checked_again_without_replaying_until_something_changes(self):
        tool = TrackerQuery(lambda knowledge: True)
        tool.call('lookup', kb_slug=self.kb.slug)
        snapshot = tool.evidence[0]
        hits = tracker_query.CHECKS['hit']
        self.assertTrue(validate_snapshot(snapshot, self.user))
        self.assertEqual(tracker_query.CHECKS['hit'], hits)
        self.assertTrue(validate_snapshot(snapshot, self.user))
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)
        TrackerRow.objects.filter(pk=self.rows[0].pk).update(values={'项目名称': '改动', '次数': 0})
        self.assertFalse(validate_snapshot(snapshot, self.user))
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)
        self.assertFalse(validate_snapshot(snapshot, get_user_model().objects.create_user('stranger')))
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)

    def test_a_table_designed_from_documents_follows_its_entries(self):
        sheet = TrackerSheet.objects.create(tracker=self.tracker, definition={
            'source': 'documents', 'name': '文档设计表', 'grain': '一条', 'view': {'kind': 'detail'},
            'fields': [{'label': '景点'}, {'label': '游客', 'type': 'number'}]})
        origin = TrackerSheetSource.objects.create(sheet=sheet, document=self.document, status='ready')
        entry = TrackerSheetEntry.objects.create(source=origin, position=1, values={'景点': '高温景点', '游客': 3})
        first = self.ask()
        self.assertEqual(first['total_matched'], 1)
        TrackerSheetEntry.objects.filter(pk=entry.pk).update(values={'景点': '低温景点', '游客': 4})
        second = self.ask()
        self.assertIn('低温景点', encode(second))
        self.assertEqual(encode(self.ask()), encode(second))

    def test_triggers_a_rebuilt_table_lost_are_put_back_and_everything_is_checked_again(self):
        with connection.cursor() as cursor:
            cursor.execute('DROP TRIGGER tracker_change_row_insert')
        tracker_counters.STATE.update(ready=False, repaired=0, failed='')
        start = counter(f't{self.tracker.pk}')
        self.assertTrue(tracker_counters.ensure())
        self.assertEqual((tracker_counters.STATE['ready'], counter(f't{self.tracker.pk}')), (True, start + 1))
        TrackerRow.objects.create(tracker=self.tracker, status='done', values={'项目名称': '新来的'})
        self.assertEqual(counter(f't{self.tracker.pk}'), start + 2)
        self.assertTrue(tracker_counters.ensure())  # looked at once; nothing to repair the second time
        self.assertEqual(tracker_counters.STATE['repaired'], 1)

    def test_without_the_counters_nothing_is_kept_and_the_answer_is_still_right(self):
        saved = dict(tracker_counters.TRIGGERS)
        with connection.cursor() as cursor:
            cursor.execute('DROP TRIGGER tracker_change_row_insert')
        tracker_counters.STATE.update(ready=False, repaired=0, failed='')
        kept = (tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed'])
        try:
            with patch.object(tracker_counters, 'TRIGGERS', (('tracker_change_row_insert', 'this is not SQL'),)):
                self.assertEqual(self.ask()['total_matched'], 6)
                self.assertEqual(self.ask()['total_matched'], 6)
            self.assertEqual(tracker_query.check_report()['counters'], 'failed: OperationalError')
            self.assertEqual((tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed']), kept)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(saved['tracker_change_row_insert'])
            tracker_counters.STATE.update(ready=False, repaired=0, failed='')
        self.assertTrue(tracker_counters.ensure())
        repaired = tracker_counters.STATE['repaired']  # the empty tables of a new test take the mark with them
        self.assertTrue(tracker_counters.ensure())
        self.assertEqual(tracker_counters.STATE['repaired'], repaired)
        self.ask()
        hits = tracker_query.CHECKS['hit']
        self.ask()
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)

    def test_a_card_sees_the_library_its_materials_are_in_closing(self):
        shared = KnowledgeBase.objects.create(name='公共材料', slug='card-shared', visibility='shared')
        item = TrackerItem.objects.create(tracker=self.tracker, name='一套材料')
        Document.objects.create(kb=shared, original_name='材料.pdf', file_type='pdf', status='completed', tracker_item=item)
        TrackerRow.objects.create(tracker=self.tracker, item=item, status='done', values={'项目名称': '成套设备', '次数': 8})
        service = TrackerQuery(lambda knowledge: True)
        json.loads(service.call('lookup', kb_slug=self.kb.slug, columns=['项目名称', '次数'],
                                presentation='text', presentation_version=2))
        json.loads(service.show_value(field='次数', title='次数'))
        card = service.evidence[-1]
        hits = tracker_query.CHECKS['hit']
        self.assertTrue(validate_snapshot(card, self.user))
        self.assertTrue(validate_snapshot(card, self.user))
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)
        KnowledgeBase.objects.filter(pk=shared.pk).update(visibility='individual')  # only its owner may read it now
        self.assertFalse(validate_snapshot(card, self.user))

    def test_a_chart_is_checked_against_the_answer_of_last_time(self):
        from kb.tracker_visualizations import agent_visualization
        service = TrackerQuery(lambda knowledge: True)
        agent_visualization(self.user, lambda knowledge: True, service, self.kb.slug,
                            {'kind': 'progress', 'operation': 'sum', 'measure': '次数', 'target': 20})
        chart = service.evidence[-1]
        with CaptureQueriesContext(connection) as first:
            self.assertTrue(validate_snapshot(chart, self.user))
        with CaptureQueriesContext(connection) as again:
            self.assertTrue(validate_snapshot(chart, self.user))
        self.assertTrue(any('"kb_trackerrow"' in query['sql'] for query in first.captured_queries))
        self.assertFalse(any('"kb_trackerrow"' in query['sql'] for query in again.captured_queries))
        TrackerRow.objects.filter(pk=self.rows[0].pk).update(values={'项目名称': '改过', '次数': 100})
        self.assertFalse(validate_snapshot(chart, self.user))

    def test_a_new_wording_of_the_triggers_replaces_the_old_one(self):
        name = f't{self.tracker.pk}'
        start = counter(name)
        with patch.object(tracker_counters, 'VERSION', tracker_counters.VERSION - 1):  # wording the code does not have
            tracker_counters.STATE.update(ready=False, repaired=0, failed='')
            self.assertTrue(tracker_counters.ensure())
        self.assertEqual((counter(name), dict(tracker_counters.versions([tracker_counters.MARK]))[tracker_counters.MARK]),
                         (start + 1, tracker_counters.VERSION))
        self.assertEqual(tracker_counters.STATE['repaired'], 1)
        with connection.cursor() as cursor:
            cursor.execute('SELECT name FROM sqlite_master WHERE type = %s', ['trigger'])
            present = {row[0] for row in cursor.fetchall()}
        self.assertTrue(set(tracker_counters.NAMES) <= present)
        self.assertTrue(tracker_counters.ensure())  # looked at once; nothing to repair the second time
        self.assertEqual(tracker_counters.STATE['repaired'], 1)

    def test_a_transaction_is_answered_from_last_time_only_while_another_connection_sees_the_same_numbers(self):
        self.ask()
        with transaction.atomic():
            hits = tracker_query.CHECKS['hit']
            self.ask()
            self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)
        with transaction.atomic():  # its own writes are not in the numbers another connection sees
            TrackerRow.objects.filter(pk=self.rows[0].pk).update(values={'项目名称': '事务里的', '次数': 3})
            hits, replayed = tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed']
            answer = self.ask()
            self.assertEqual((tracker_query.CHECKS['hit'], tracker_query.CHECKS['replayed']), (hits, replayed + 1))
        self.assertIn('事务里的', encode(answer))
        with transaction.atomic():  # committed now: the first look reads, the second takes the answer of that look
            self.assertIn('事务里的', encode(self.ask()))
            self.assertIn('事务里的', encode(self.ask()))
            self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)

    def test_the_messages_of_a_conversation_are_checked_again_without_reading_the_rows(self):
        from django.urls import reverse
        from kb.models import Conversation, Message
        tool = TrackerQuery(lambda knowledge: True)
        tool.call('lookup', kb_slug=self.kb.slug)
        snapshot = tool.evidence[0]
        conversation = Conversation.objects.create(thread_id='checked-thread', user=self.user, kb=self.kb)
        Message.objects.create(conversation=conversation, role=Message.Role.AI, content='回答', citations=[
            {'kind': 'tracker', 'kb_slug': self.kb.slug, 'result_digest': snapshot['result_digest'],
             'tracker_snapshot': snapshot}])
        self.client.force_login(self.user)
        address = reverse('kb:conv_messages', args=['checked-thread'])
        with CaptureQueriesContext(connection) as first:
            opened = self.client.get(address).json()
        with CaptureQueriesContext(connection) as again:
            self.assertEqual(self.client.get(address).json(), opened)
        self.assertEqual(len(opened['messages'][0]['citations']), 1)  # still shown: the check passed
        self.assertTrue(any('"kb_trackerrow"' in query['sql'] for query in first.captured_queries))
        self.assertFalse(any('"kb_trackerrow"' in query['sql'] for query in again.captured_queries))

    def test_the_answers_kept_hold_a_bounded_room(self):
        with patch.object(tracker_query, 'CHECKED_CHARS', 1):
            first = self.ask(query='设备1')
            self.assertEqual(tracker_query.check_report()['kept'], 0)
        self.assertEqual(encode(self.ask(query='设备1')), encode(first))

    def test_a_database_put_back_has_no_answer_of_before(self):
        early = self.ask()
        name = f't{self.tracker.pk}'
        mark = dict(tracker_counters.versions([name]))[name]
        TrackerRow.objects.create(tracker=self.tracker, status='done', values={'项目名称': '后来加的', '次数': 9})
        self.ask()
        with connection.cursor() as cursor:  # a copy from before is put back, and the same number of writes follows
            cursor.execute('UPDATE kb_trackerchange SET version = %s WHERE name = %s', [mark - 1, name])
        TrackerRow.objects.filter(pk=self.rows[0].pk).update(values={'项目名称': '还原后改的', '次数': 1})
        after = self.ask()
        self.assertIn('还原后改的', encode(after))
        self.assertNotEqual(encode(after), encode(early))
        hits = tracker_query.CHECKS['hit']
        self.assertEqual(self.ask(), after)
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 1)

    def test_rolled_back_edit_does_not_invalidate_committed_answers(self):
        committed = self.ask()
        with transaction.atomic():
            TrackerRow.objects.filter(pk=self.rows[0].pk).update(status='pending')
            self.assertEqual(self.ask()['total_matched'], 5)
            transaction.set_rollback(True)
        hits = tracker_query.CHECKS['hit']
        for _ in range(3):
            self.assertEqual(self.ask(), committed)
        self.assertEqual(tracker_query.CHECKS['hit'], hits + 3)

    def test_missing_counter_bypasses_reuse_after_a_field_selection_change(self):
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(category='business', active_fields=['次数'])
        self.assertEqual(self.ask()['columns'], ['次数'])
        TrackerChange.objects.filter(pk=f't{self.tracker.pk}').delete()
        self.assertEqual(self.ask()['columns'], ['次数'])
        KnowledgeBase.objects.filter(pk=self.kb.pk).update(active_fields=None)
        self.assertEqual(self.ask()['columns'], ['项目名称', '次数'])


class TrackerCounterMigrationTests(TransactionTestCase):
    def test_upgrade_seeds_existing_trackers_and_sheets_without_resetting_versions(self):
        from django.db.migrations.executor import MigrationExecutor
        def migrate(target):
            return MigrationExecutor(connection).migrate([("kb", target)]).apps

        target = '0104_backfill_tracker_counters'
        # Restore the latest schema, including tables added after the counters migration.
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes("kb")
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        old = migrate('0102_tracker_row_order_indexes')
        kb = old.get_model("kb", "KnowledgeBase").objects.create(name='Old tracker', slug='old-tracker')
        tracker = old.get_model("kb", "KbTracker").objects.create(kb=kb, fields=[{'label': 'A'}])
        sheet = old.get_model("kb", "TrackerSheet").objects.create(tracker=tracker, definition={})
        current = migrate('0103_tracker_change_counters')
        library = current.get_model("kb", "KnowledgeBase").objects.create(name='New tracker', slug='new-tracker')
        fresh = current.get_model("kb", "KbTracker").objects.create(kb=library)
        current.get_model("kb", "TrackerRow").objects.create(tracker=fresh)
        before = counter(f't{fresh.pk}')
        self.assertIsNone(counter(f't{tracker.pk}'))
        updated = migrate(target)
        self.assertEqual((counter(f't{tracker.pk}'), counter(f's{sheet.pk}'), counter(f't{fresh.pk}')), (1, 1, before))
        updated.get_model("kb", "KnowledgeBase").objects.filter(pk=kb.pk).update(active_fields=['A'])
        self.assertEqual((counter(f't{tracker.pk}'), counter(f's{sheet.pk}')), (2, 2))


class DocumentReadOnceTests(TestCase):
    """A document named by many citations of one request is read and fingerprinted once."""
    def test_citations_of_one_document_are_checked_with_one_read(self):
        user = get_user_model().objects.create_user('document-reader')
        document = Document.objects.create(kb=library(user, 'read-once'), original_name='报告.pdf', file_type='pdf',
                                           status='completed', md_content='正文' * 500)
        citations = [{'kind': 'text', 'doc_id': str(document.pk), 'document_digest': digest(document.md_content)} for _ in range(4)]
        with CaptureQueriesContext(connection) as captured:
            self.assertTrue(visible_citations(citations, user))
        self.assertEqual(sum('FROM "kb_document"' in query['sql'] for query in captured.captured_queries), 1)
        self.assertFalse(visible_citations([{**citations[0], 'document_digest': '0' * 64}], user))
        for not_a_document in (None, 'abc', ['x'], {}):
            self.assertFalse(visible_citations([{**citations[0], 'doc_id': not_a_document}], user), not_a_document)
        Document.objects.filter(pk=document.pk).update(md_content='换过的正文')
        self.assertFalse(visible_citations(citations, user))

    def test_history_holds_only_metadata_even_when_a_check_reads_the_body(self):
        from kb.publication import completed_document
        user = get_user_model().objects.create_user('history-reader')
        kb = library(user, 'history-metadata')
        cache = {}
        for i in range(3):
            doc = Document.objects.create(kb=kb, original_name=f'{i}.pdf', status='completed',
                                          md_content='正文' * 5000, html_content='html' * 5000)
            self.assertTrue(visible_citations([{'kind': 'text', 'doc_id': str(doc.pk),
                                               'document_digest': digest(doc.md_content)}], user, cache))
            # Excerpt and outline checks may request the actual OCR text.
            instance = completed_document(str(doc.pk), cache)
            self.assertEqual(instance.md_content, doc.md_content)
        self.assertEqual(len(cache), 3)
        self.assertTrue(all({'md_content', 'html_content'} <= entry.get_deferred_fields() for entry in cache.values()))


class ChunkMemoryTests(TestCase):
    """The chunks of a document are read from the index once while nothing wrote to it."""
    def setUp(self):
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory()))))

    def test_cache_bounds_large_documents_and_empty_results(self):
        kb = KnowledgeBase.objects.create(name="lib", slug="lib")
        Document.objects.create(kb=kb, original_name="large", status="completed")
        chunk = SimpleNamespace(metadata={'source': 'large'}, page_content='x' * 100)
        keyword_index.add_chunks('lib', [chunk], ['key'])
        with patch.object(keyword_index, '_CHUNKS_LIMIT', 40), patch.object(keyword_index, '_CHUNKS_MAX_DOCUMENTS', 3):
            self.assertEqual(keyword_index.get_chunks('lib', 'large')[0]['text'], chunk.page_content)
            self.assertNotIn(('lib', 'large'), keyword_index._CHUNKS)
            for n in range(6):
                self.assertEqual(keyword_index.get_chunks('lib', str(n)), [])
            self.assertEqual(list(keyword_index._CHUNKS), [('lib', '3'), ('lib', '4'), ('lib', '5')])
            self.assertLessEqual(keyword_index._CHUNKS_CHARS[0], 40)

    def test_a_document_is_read_again_only_after_the_index_is_written(self):
        kb = KnowledgeBase.objects.create(name="memory-lib", slug="memory-lib")
        Document.objects.create(kb=kb, original_name="报告.pdf", status="completed")
        page = SimpleNamespace(metadata={'source': '报告.pdf'}, page_content='设备 ABC-1 合格')
        with patch.object(keyword_index, '_conn', wraps=keyword_index._conn) as opened:
            self.assertEqual(keyword_index.get_chunks('memory-lib', '报告.pdf'), [])
            keyword_index.add_chunks('memory-lib', [page], ['chunk-1'])
            wanted = [{'text': '设备 ABC-1 合格', 'section': '', 'chunk_id': 'chunk-1'}]
            self.assertEqual(keyword_index.get_chunks('memory-lib', '报告.pdf'), wanted)
            self.assertEqual(opened.call_count, 3)  # nothing there yet, the write, one read
            self.assertEqual(keyword_index.get_chunks('memory-lib', '报告.pdf'), wanted)
            first = keyword_index.get_chunks('memory-lib', '报告.pdf')
            first[0]['text'] = '改过的副本'
            self.assertEqual(keyword_index.get_chunks('memory-lib', '报告.pdf'), wanted)
            # Another process writes the index through a connection of its own.
            with closing(sqlite3.connect(Path(settings.DATA_DIR) / 'keyword.db')) as other:
                other.executemany("INSERT INTO chunk (kb_slug, source, section, text, chunk_id) VALUES (?, ?, '', ?, ?)",
                                  [('memory-lib', '报告.pdf', '别的进程写的' * 200, f'chunk-{n}') for n in range(100)])
                other.commit()
            self.assertEqual(len(keyword_index.get_chunks('memory-lib', '报告.pdf')), 101)
            keyword_index.delete_doc('memory-lib', '报告.pdf')
            self.assertEqual(keyword_index.get_chunks('memory-lib', '报告.pdf'), [])
            self.assertEqual(opened.call_count, 6)
