from __future__ import annotations

"""查表翻页按索引顺序取最新的行、计数只读索引、关键词每行只读一次。结果必须与给整张表排序逐字节相同。"""
import json
import string
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.utils import timezone

from kb import tracker_query
from kb.models import (Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow, TrackerSheet, TrackerSheetEntry,
                       TrackerSheetSource)
from kb.tracker_query import TrackerQuery, encode

FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def whole_table(slug, **params):
    """The same question answered by sorting the whole table, which is what every page did before."""
    with patch.object(tracker_query, 'ORDERED_IDS', 0):
        return TrackerQuery(lambda library: True).lookup(kb_slug=slug, **params)


class OrderedPageTests(TestCase):
    """A page is the newest rows: business time where a row has one, update time otherwise, newest id first among equals."""
    def setUp(self):
        self.kb = KnowledgeBase.objects.create(name='排序库', slug='order-lib', visibility='individual')
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True,
                                                fields=[{'label': name} for name in ('项目名称', '采集日期', '次数')])
        self.service = TrackerQuery(lambda library: True)
        self.base = timezone.now().replace(microsecond=0)
        off = Document.objects.create(kb=self.kb, original_name='停用.pdf', file_type='pdf', status='disabled')
        on = Document.objects.create(kb=self.kb, original_name='在用.pdf', file_type='pdf', status='completed')
        member = TrackerItem.objects.create(tracker=self.tracker, name='缺一份的材料')
        Document.objects.create(kb=self.kb, original_name='成员.pdf', file_type='pdf', status='disabled', tracker_item=member)
        whole = TrackerItem.objects.create(tracker=self.tracker, name='齐全的材料')
        plan = [('mapped', 3), ('mapped', 3), ('mapped', 5), ('mapped', 8), ('mapped', 8), ('mapped', 8),
                ('updated', 5), ('updated', 25), ('updated', 100), ('updated', 1), ('updated', 400),
                ('blank', 0), ('blank', 0),  # 配置了业务时间但这一行没解析出来：排在最后
                ('other', 2),               # 规则指向看不见的字段：按更新时间
                ('document', 7), ('report', 9)]
        for index, (kind, age) in enumerate(plan):
            row = TrackerRow(tracker=self.tracker, status='done', report_number=1 if kind == 'report' else 0,
                             document=on if kind in ('document', 'report') else None, item=whole if kind == 'document' else None,
                             values={'项目名称': f'记录{index}', '采集日期': '2024-01-05', '次数': index})
            if kind in ('mapped', 'other'):
                row.event_at, row.event_time_text = self.base - timedelta(days=age), '2024-01-05' if kind == 'mapped' else '2023-01-01'
                row.event_time_rule = {'field': '采集日期' if kind == 'mapped' else '别的字段'}
            if kind == 'blank':
                row.event_time_text, row.event_time_rule = '', {'field': '采集日期'}
            row.save()
            TrackerRow.objects.filter(pk=row.pk).update(updated_at=self.base - timedelta(hours=age, seconds=index))
        for kind in ('mapped', 'updated'):
            TrackerRow.objects.create(tracker=self.tracker, status='pending', values={'项目名称': f'还没完成{kind}'})
        TrackerRow.objects.create(tracker=self.tracker, status='done', document=off, values={'项目名称': '停用文档的记录'})
        TrackerRow.objects.create(tracker=self.tracker, status='done', item=member, values={'项目名称': '材料不全的记录'})

    def expected(self, trackers=None):
        """Newest first, worked out from the stored rows without asking the database to sort."""
        rows = []
        for row in TrackerRow.objects.filter(status='done').select_related('document'):
            if trackers is not None and row.tracker_id not in trackers:
                continue
            if row.document_id and row.document.status == 'disabled':
                continue
            if row.item_id and Document.objects.filter(tracker_item_id=row.item_id, status='disabled').exists():
                continue
            labels = {field['label'] for field in row.tracker.fields}
            business = row.event_time_text is not None and row.event_time_rule.get('field') in labels
            rows.append((row.event_at if business else row.updated_at, row.pk))
        return [pk for _, pk in sorted(rows, key=lambda item: (item[0] is None, -item[0].timestamp() if item[0] else 0, -item[1]))]

    def statements(self, **params):
        """Every statement of one question with the plan SQLite gives it."""
        kept = []

        class Keep:
            def __call__(self, execute, sql, pars, many, context):
                kept.append((sql, pars))
                return execute(sql, pars, many, context)

        with connection.execute_wrapper(Keep()):
            self.service.lookup(kb_slug=self.kb.slug, **params)
        plans = []
        for sql, pars in kept:
            with connection.cursor() as cursor:
                cursor.execute('EXPLAIN QUERY PLAN ' + sql, pars)
                plans.append((sql, ' | '.join(line[3] for line in cursor.fetchall())))
        return plans

    def test_pages_are_the_newest_rows_and_the_same_as_sorting_the_whole_table(self):
        expected = self.expected()
        self.assertEqual(len(expected), 16)
        for offset, limit in ((0, 20), (5, 7), (13, 100), (0, 3), (1, 1)):
            page = self.service.lookup(kb_slug=self.kb.slug, offset=offset, limit=limit)
            self.assertEqual([row['row_id'] for row in page['rows']], expected[offset:offset + limit])
            self.assertEqual((page['total_matched'], page['has_more']),
                             (len(expected), offset + len(page['rows']) < len(expected)))
            self.assertEqual(encode(page), encode(whole_table(self.kb.slug, offset=offset, limit=limit)))

    def test_counting_reads_the_index_alone_and_no_statement_sorts_the_table(self):
        plans = self.statements(limit=5)
        counted = [plan for sql, plan in plans if sql.startswith('SELECT COUNT(*)')]
        self.assertEqual(len(counted), 1)
        self.assertIn('USING COVERING INDEX tracker_row_order_', counted[0])
        newest = [plan for sql, plan in plans if ' AS "pk" FROM "kb_trackerrow"' in sql]
        self.assertEqual(len(newest), 2)  # one for rows with a business time, one for the others
        for plan in newest:
            self.assertIn('USING INDEX tracker_row_order_', plan)
            self.assertNotIn('TEMP B-TREE FOR ORDER BY', plan)
        shown = [plan for sql, plan in plans if ' AS "library_slug"' in sql]
        self.assertEqual(len(shown), 1)
        self.assertIn('USING INTEGER PRIMARY KEY (rowid=?)', shown[0])

    def test_returned_rows_still_match_after_a_worker_changes_their_status(self):
        newest_ids = tracker_query.newest_ids
        def move_to_pending(*args):
            ids = newest_ids(*args)
            TrackerRow.objects.filter(pk__in=ids).update(status='pending')
            return ids
        with patch.object(tracker_query, 'newest_ids', side_effect=move_to_pending):
            result = self.service.lookup(kb_slug=self.kb.slug, limit=100)
        self.assertEqual((result['total_matched'], result['rows']), (0, []))

    def test_keyword_page_is_recounted_when_a_candidate_no_longer_matches(self):
        row = TrackerRow.objects.create(tracker=self.tracker, status='done', values={'项目名称': '即将改名'})
        renamed = False

        def rename_before_page(execute, sql, params, many, context):
            nonlocal renamed
            if not renamed and ' AS "library_slug"' in sql:
                renamed = True
                TrackerRow.objects.filter(pk=row.pk).update(values={'项目名称': '新名称'})
            return execute(sql, params, many, context)

        with connection.execute_wrapper(rename_before_page):
            result = self.service.lookup(kb_slug=self.kb.slug, query='即将改名')
        self.assertTrue(renamed)
        self.assertEqual((result['total_matched'], result['rows'], result['has_more']), (0, [], False))

    def test_tables_of_one_folder_are_merged_newest_first(self):
        folder = KnowledgeBase.objects.create(name='目录', slug='order-folder', category='business', is_folder=True)
        trackers = []
        for number, (slug, names) in enumerate((('order-a', ('项目名称', '采集日期', '次数')),
                                                ('order-b', ('设备', '采集日期')), ('order-c', ('设备',)))):
            library = KnowledgeBase.objects.create(name=slug, slug=slug, category='business', parent=folder)
            trackers.append(KbTracker.objects.create(kb=library, enabled=True, fields=[{'label': name} for name in names]))
        for index in range(12):
            for number, tracker in enumerate(trackers):
                row = TrackerRow.objects.create(
                    tracker=tracker, status='done' if index % 5 else 'proposed',
                    event_at=self.base - timedelta(days=index % 4), event_time_text='2024-01-05', event_time_rule={'field': '采集日期'},
                    values={'设备': f'设备{index}', '项目名称': f'记录{index}', '采集日期': '2024-01-05', '次数': index})
                TrackerRow.objects.filter(pk=row.pk).update(updated_at=self.base - timedelta(hours=index * 3 + number))
        expected = self.expected({tracker.pk for tracker in trackers})
        self.assertEqual(len(expected), 27)  # the third table has no 采集日期: its rows go by update time
        for offset, limit in ((0, 7), (5, 4), (0, 100)):
            page = self.service.lookup(kb_slug=folder.slug, offset=offset, limit=limit)
            self.assertEqual([row['row_id'] for row in page['rows']], expected[offset:offset + limit])
            self.assertEqual(page['total_matched'], len(expected))
            self.assertEqual(encode(page), encode(whole_table(folder.slug, offset=offset, limit=limit)))

    def test_a_table_designed_from_records_is_paged_the_same_way(self):
        sheet = TrackerSheet.objects.create(tracker=self.tracker, definition={
            'source': 'records', 'name': '设计表', 'grain': '每条记录',
            'fields': [{'label': '项目名称'}, {'label': '采集日期', 'type': 'date'}, {'label': '次数', 'type': 'number'}],
            'view': {'kind': 'detail', 'rows': []}})
        for chosen in (sheet.pk, None):
            for params in ({}, {'query': '记录'}, {'offset': 2, 'limit': 3}, {'query': '记录1'}, {'status': 'all', 'limit': 50},
                           {'query': '记录', 'metrics': [{'op': 'sum', 'field': '次数', 'as': 'total'}]}):
                page = self.service.lookup(kb_slug=self.kb.slug, sheet_id=chosen, **params)
                self.assertEqual(encode(page), encode(whole_table(self.kb.slug, sheet_id=chosen, **params)), (chosen, params))
            ids = [row['row_id'] for row in self.service.lookup(kb_slug=self.kb.slug, sheet_id=chosen)['rows']]
            self.assertEqual(ids, self.expected()[:20])

    def test_a_scope_that_adds_its_own_rows_still_counts_and_pages(self):
        class Chosen(TrackerQuery):
            """Adds a condition of its own, as the question about one set of documents does."""
            def _rows(self, tables):
                return super()._rows(tables).filter(external_id='EXT-9')

        chosen = [TrackerRow.objects.create(tracker=self.tracker, status='done', external_id='EXT-9',
                                            event_time_text='2024-01-05', event_time_rule={'field': '采集日期'},
                                            event_at=self.base - timedelta(days=age), values={'项目名称': f'选定{age}'})
                  for age in (2, 2, 6)]
        expected = [pk for pk in self.expected() if pk in {row.pk for row in chosen}]
        self.assertEqual(len(expected), 3)
        page = Chosen(lambda library: True).lookup(kb_slug=self.kb.slug, limit=2)
        self.assertEqual(([row['row_id'] for row in page['rows']], page['total_matched']), (expected[:2], 3))
        with patch.object(tracker_query, 'ORDERED_IDS', 0):
            whole = Chosen(lambda library: True).lookup(kb_slug=self.kb.slug, limit=2)
        self.assertEqual(encode(page), encode(whole))


class DesignedFromDocumentsTests(TestCase):
    """The rows of a table designed from documents are not tracker records; questions about them still work."""
    def setUp(self):
        self.kb = KnowledgeBase.objects.create(name='文档表库', slug='entry-lib', visibility='individual')
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{'label': '项目名称'}])
        document = Document.objects.create(kb=self.kb, original_name='来源 报告.pdf', file_type='pdf', status='completed')
        self.sheet = TrackerSheet.objects.create(tracker=tracker, definition={
            'source': 'documents', 'name': '文档设计表', 'grain': '一条', 'view': {'kind': 'detail'},
            'fields': [{'label': '景点', 'column': '地点'}, {'label': '游客', 'type': 'number', 'column': '人数'}]})
        origin = TrackerSheetSource.objects.create(sheet=self.sheet, document=document, status='ready')
        TrackerSheetEntry.objects.bulk_create([TrackerSheetEntry(source=origin, position=number + 1,
                                                                 values={'景点': name, '游客': number})
                                               for number, name in enumerate(['高温景点', '低温景点', '高温泵站'])])

    def test_keywords_and_questions_about_the_document_are_answered(self):
        service = TrackerQuery(lambda library: True)
        page = service.lookup(kb_slug=self.kb.slug)  # one document time for all: newest entry first
        self.assertEqual((page['total_matched'], [row['source_row'] for row in page['rows']]), (3, [3, 2, 1]))
        questions = [{'query': '高温'}, {'filters': [{'field': '$document_name', 'op': 'contains', 'value': '报告'}]},
                     {'filters': [{'field': '游客', 'op': 'gte', 'value': 1}]},
                     {'order_by': [{'field': '$record_time', 'direction': 'asc'}]}, {'query': '泵站', 'limit': 1}]
        for params in questions:
            page = service.lookup(kb_slug=self.kb.slug, **params)
            self.assertEqual(encode(page), encode(whole_table(self.kb.slug, **params)), params)
        hot = service.lookup(kb_slug=self.kb.slug, query='高温')
        self.assertEqual(([row['values']['景点'] for row in hot['rows']], hot['total_matched']), (['高温泵站', '高温景点'], 2))
        named = service.lookup(kb_slug=self.kb.slug, filters=[{'field': '$document_name', 'op': 'contains', 'value': '报告'}])
        self.assertEqual(named['total_matched'], 3)


class KeywordTests(TestCase):
    """A keyword is read once per row and sees only the fields that are visible for the row's own tracker."""
    def setUp(self):
        self.folder = KnowledgeBase.objects.create(name='目录', slug='keyword-folder', category='business', is_folder=True)
        self.libraries, self.trackers = {}, {}
        for slug, selected in (('keyword-a', None), ('keyword-b', ['项目名称'])):
            self.libraries[slug] = KnowledgeBase.objects.create(name=slug, slug=slug, category='business',
                                                                parent=self.folder, active_fields=selected)
            self.trackers[slug] = KbTracker.objects.create(kb=self.libraries[slug], enabled=True,
                                                           fields=[{'label': '项目名称'}, {'label': '内部备注'}])
        self.service = TrackerQuery(lambda library: True)
        report = Document.objects.create(kb=self.libraries['keyword-a'], original_name='高温 报告.pdf', file_type='pdf', status='completed')
        plan = [(self.trackers['keyword-a'], '高温泵', ['hot part', '备注'], None, ''),  # a list is searched as its text
                (self.trackers['keyword-a'], '低温阀', '高温机密', None, 'EXT-9'),
                (self.trackers['keyword-a'], 'ABC-1', 'x', None, 'a_b'), (self.trackers['keyword-a'], '泵站', 'a_b', None, ''),
                (self.trackers['keyword-a'], '数字', 'x', None, ''), (self.trackers['keyword-a'], 'axb 带文档', 'x', report, ''),
                (self.trackers['keyword-b'], '高温阀', '普通', None, ''), (self.trackers['keyword-b'], '低温泵', '高温机密', None, 'abc-2'),
                (self.trackers['keyword-b'], '普通设备', '也没有', None, '')]
        for index, (tracker, name, note, document, external) in enumerate(plan):
            TrackerRow.objects.create(
                tracker=tracker, status='done', document=document, report_number=1 if document else 0, external_id=external,
                values={'项目名称': name, '内部备注': note, '次数': 2024 if index == 4 else index, '合格': index == 1, '说明': None})
        self.rows = list(TrackerRow.objects.filter(status='done').select_related('document', 'tracker'))

    def expected(self, query, trackers):
        """SQLite's LIKE folds the case of ASCII letters only and takes the keyword literally."""
        def text(value):
            if value is None:
                return None
            if isinstance(value, bool):
                return 'true' if value else 'false'
            return json.dumps(value) if isinstance(value, (list, dict)) else str(value)

        found = []
        for row in self.rows:
            if row.tracker_id not in trackers:
                continue
            selected = self.libraries[row.tracker.kb.slug].active_fields
            visible = [field['label'] for field in row.tracker.fields if selected is None or field['label'] in selected]
            texts = [row.document.original_name if row.document_id else '', row.external_id]
            texts += [text(row.values[label]) for label in visible]
            if any(piece is not None and query.translate(FOLD) in piece.translate(FOLD) for piece in texts):
                found.append(row.pk)
        return sorted(found)

    def test_a_keyword_matches_visible_fields_only_and_is_read_once_per_row(self):
        for query in ('高温', 'abc', '2024', 'true', 'a_b', 'hot', '普通', 'null', '报告', 'ext'):
            for slug in ('keyword-a', 'keyword-b', 'keyword-folder'):
                tables = set(self.trackers) if slug == 'keyword-folder' else {slug}
                trackers = {self.trackers[name].pk for name in tables}
                page = self.service.lookup(kb_slug=slug, query=query, limit=100)
                self.assertEqual(sorted(row['row_id'] for row in page['rows']), self.expected(query, trackers), (query, slug))
                self.assertEqual(page['total_matched'], len(self.expected(query, trackers)))
                self.assertEqual(encode(page), encode(whole_table(slug, query=query, limit=100)))
        self.assertEqual(self.expected('高温机密', {self.trackers['keyword-b'].pk}), [])  # 内部备注 is hidden in the second table

    def test_matching_ids_can_be_used_as_a_subquery_of_the_same_table(self):
        matching = self.service.lookup(kb_slug='keyword-folder', query='高温', _matching_ids=True)
        ids = TrackerRow.objects.filter(pk__in=matching, tracker=self.trackers['keyword-a']).values_list('pk', flat=True)
        self.assertEqual(sorted(ids), self.expected('高温', {self.trackers['keyword-a'].pk}))
