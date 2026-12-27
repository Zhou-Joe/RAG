from __future__ import annotations

"""追踪表只读查询：数据库过滤/汇总、字段预览和单轮共享输出预算。"""

import json
import math
import threading
from collections import OrderedDict
from datetime import date

from django.db.models import Avg, Case, Count, Exists, Expression, F, FloatField, IntegerField, JSONField, Max, Min, OuterRef, Q, Sum, TextField, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Substr, Trim

from .models import KbTracker, KnowledgeBase, TrackerItem, TrackerRow, TrackerSheet, TrackerSheetEntry
from .feed_timestamps import mapped_time, record_time

RESPONSE_CHARS = 24000
TURN_CHARS = 240000
PRESENTATION_CHARS = 60000
CELL_CHARS = 800
NUMERIC = r'^[-+]?[0-9]+([.][0-9]+)?([eE][-+]?[0-9]+)?$'
CURRENT_SHEET = object()  # An explicit None selects the original records for archive views and replay.
ORDERED_IDS = 900  # At most this many ids name the page, so the query stays below SQLite's oldest limit.
CHECKED_LIMIT = 4000  # Answers kept from an earlier check while the counters stood still.
CHECKED_CHARS = 32_000_000  # How many characters they hold together: a chart is checked against a whole result.
CHECKED_LARGEST = 500_000  # The largest answer kept, the whole result a chart is built from (see tracker_visualizations).
_CHECKED = OrderedDict()
_KEPT = {'chars': 0, 'generation': 0}
_CHECKED_LOCK = threading.Lock()
_HIGHEST = {}  # The largest counter of each table this process has read: a smaller one means the database was put back.
CHECKS = {'hit': 0, 'replayed': 0}


def filter_type(rule):
    """Infer only from JSON numbers. Never coerce identifier strings such as "0012"."""
    if 'type' in rule:
        return rule['type']
    value = rule.get('value')
    if rule.get('op') == 'between' and isinstance(value, list) and len(value) == 2:
        return 'number' if all(type(bound) in (int, float) for bound in value) else 'text'
    return 'number' if type(value) in (int, float) else 'text'


def _reset_answers():
    _CHECKED.clear()
    _HIGHEST.clear()
    _KEPT['chars'] = 0
    _KEPT['generation'] += 1


def forget_answers():
    with _CHECKED_LOCK:
        _reset_answers()


def keep_answer(question, counters, text):
    with _CHECKED_LOCK:
        if question[0] != _KEPT['generation']:
            return  # This lookup started before a restore.
        before = _CHECKED.get(question)
        if before is not None:
            _KEPT['chars'] -= len(before[1])
        _CHECKED[question] = (counters, text)
        _CHECKED.move_to_end(question)
        _KEPT['chars'] += len(text)
        while len(_CHECKED) > CHECKED_LIMIT or _KEPT['chars'] > CHECKED_CHARS:
            gone = _CHECKED.popitem(last=False)
            _KEPT['chars'] -= len(gone[1][1])


def check_report():
    """For the queue check: how many answers are kept, and how often one was used instead of reading the rows again."""
    from . import tracker_counters
    with _CHECKED_LOCK:
        return {**CHECKS, 'kept': len(_CHECKED), 'counters': 'failed: ' + tracker_counters.STATE['failed'] if tracker_counters.STATE['failed']
                else 'ready' if tracker_counters.STATE['ready'] else 'not looked at yet'}


def reader(user):
    """Who asks, together with everything of theirs that decides what they may read."""
    from .access import user_departments
    return (user.pk, bool(getattr(user, 'is_staff', False)), bool(getattr(user, 'is_superuser', False)),
            tuple(sorted(user_departments(user))))


class TrackerText(KeyTextTransform):
    """SQLite 按字面字段名取标量，区分 JSON null/字符串并正确处理数字形字段名。"""
    def as_sqlite(self, compiler, connection):
        lhs, params, _ = self.preprocess_lhs(compiler, connection)
        return ("(SELECT CASE type WHEN 'null' THEN NULL WHEN 'true' THEN 'true' "
                "WHEN 'false' THEN 'false' ELSE CAST(value AS TEXT) END "
                f"FROM JSON_EACH({lhs}) WHERE key = %s LIMIT 1)", tuple(params)+(self.key_name,))


class ValueKeyword(Expression):
    """A field that is visible for the row's own tracker holds the keyword.

    The row's values are read once. Asking for each field in turn read them once per field,
    which is what made a keyword search over a large table take tens of seconds.
    """
    def __init__(self, fields, keyword):
        super().__init__(output_field=IntegerField())
        self.fields = [(pk, sorted(labels)) for pk, labels in sorted(fields.items()) if labels]
        self.keyword = keyword
        self.values = self.tracker = None

    def get_source_expressions(self):
        return [self.values, self.tracker]

    def set_source_expressions(self, expressions):
        self.values, self.tracker = expressions

    def resolve_expression(self, query=None, allow_joins=True, reuse=None, summarize=False, for_save=False):
        clone = self.copy()
        if clone.values is None:
            # Named against the row's own query once; used as a subquery later, it keeps these columns.
            clone.set_source_expressions([F('values').resolve_expression(query, allow_joins, reuse, summarize, for_save),
                                          F('tracker_id').resolve_expression(query, allow_joins, reuse, summarize, for_save)])
        return clone

    def as_sql(self, compiler, connection):
        values, params = self.values.as_sql(compiler, connection)
        tracker, tracker_params = self.tracker.as_sql(compiler, connection)
        params = list(params) + list(tracker_params)
        choice = []
        for pk, labels in self.fields:
            choice.append('WHEN %s THEN key IN (%s)' % ('%s', ','.join(['%s'] * len(labels))))
            params += [pk, *labels]
        params.append('%' + connection.ops.prep_for_like_query(self.keyword) + '%')
        return ("EXISTS (SELECT 1 FROM JSON_EACH(%s) WHERE CASE %s %s ELSE 0 END AND "
                "CASE type WHEN 'null' THEN NULL WHEN 'true' THEN 'true' WHEN 'false' THEN 'false' "
                "ELSE CAST(value AS TEXT) END LIKE %%s ESCAPE '\\')" % (values, tracker, ' '.join(choice)),
                tuple(params))


class RowSet:
    """The same rows twice: `full` returns them, `light` keeps every filter and leaves out what only a returned row needs.

    Counting and finding ids do not need the record time, which is worked out for each row.
    """
    def __init__(self, full, light=None):
        self.full, self.light = full, full if light is None else light

    def annotate(self, **expressions):
        return RowSet(self.full.annotate(**expressions), self.light.annotate(**expressions))

    def filter(self, *args, **kwargs):
        return RowSet(self.full.filter(*args, **kwargs), self.light.filter(*args, **kwargs))


def newest_ids(rows, groups, size):
    """Ids of the newest `size` rows of a tracker, read in index order.

    Record time is a business time for some rows and the update time for the others, and no index holds it.
    Each kind is stored in its own order though, so the newest of both kinds together are the newest rows.
    """
    ids = []
    for tracker_id, mapped in groups:
        branch = rows.filter(tracker_id=tracker_id).annotate(
            tq_mapped=Case(When(mapped, then=Value(1)), default=Value(0), output_field=IntegerField()))
        for wanted, column in ((1, 'event_at'), (0, 'updated_at')):
            ids += branch.filter(tq_mapped=wanted).order_by(F(column).desc(nulls_last=True), '-pk').values_list('pk', flat=True)[:size]
    return ids


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def cell(value, limit=CELL_CHARS):
    if isinstance(value, float) and not math.isfinite(value):
        return {'value': None, 'warning': '非有限数字'}
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = value if isinstance(value, str) else encode(value)
    if len(text) <= limit:
        return text
    return {'text': text[:limit], 'truncated': True, 'original_chars': len(text)}


def integer(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{name} 必须在 {low} 至 {high} 之间。')
    return value


class TrackerQuery:
    def __init__(self, allowed, evidence=None, relationship_scope=None, row_scope=None, on_snapshot=None, source_libraries=None,
                 memo=None):
        """
        memo names who is asking (`(kind, reader(user))`): a lookup asked again by them while the data is the same
        gets the answer of last time. Publishing a snapshot uses it; a tool call during a turn does not.
        """
        self.allowed = allowed
        self.evidence = evidence if evidence is not None else []
        self.remaining = TURN_CHARS
        self.presentation_remaining = PRESENTATION_CHARS
        self.lock = threading.Lock()
        from .kb_links import RelationshipScope
        self.relationship_scope = relationship_scope or RelationshipScope(allowed)
        self.row_scope = row_scope
        self.source_libraries = source_libraries
        self.on_snapshot = on_snapshot
        self.memo = memo

    def record_snapshot(self, snapshot):
        if snapshot not in self.evidence:
            self.evidence.append(snapshot)
        if self.on_snapshot:
            self.on_snapshot(snapshot)

    def call(self, method, **params):
        """并行工具调用共用同一字符预算；不截断 JSON 或假装返回完整表格。"""
        with self.lock:
            if self.remaining < 1200:
                return self._budget_notice()
            cap = min(RESPONSE_CHARS, self.remaining)
            try:
                result = getattr(self, method)(cap=cap, **params)
                text = encode(result)
                if len(text) > cap:
                    raise ValueError('字段配置过长，请指定更少字段或更小的查询范围。')
                if method == 'lookup':
                    from .publication import digest
                    source_id = result['applied_query'].get('sheet_id')
                    if source_id is not None:
                        params = {**params, 'sheet_id': source_id}
                    if result['applied_query'].get('subtable') and params.get('columns'):
                        # Replay the actual detail selection even if the current table design changes.
                        params.update(subtable=result['applied_query']['subtable'], columns=result.get('columns'))
                    snapshot = {'kind': 'tracker', 'source': '追踪表数据库查询', 'text': text,
                                'query': params, 'response_chars': cap, 'result_digest': digest(text)}
                    if result.get('chart'):
                        snapshot['chart'] = result['chart']
                    # Reference metadata stays outside the factual payload, so
                    # its digest is stable and cannot refer to itself.
                    tagged = {**result, 'result_id': snapshot['result_digest']}
                    if params.get('presentation_version', 1) == 2 and len(encode(tagged)) <= cap:result = tagged
                tables = self.tables(params.get('kb_slug', ''))
                if method == 'preview':
                    returned = {table['kb_slug'] for table in result['tables']}
                    tables = [table for table in tables if table.kb.slug in returned]
                elif result.get('rows'):
                    order = list(dict.fromkeys(row['kb_slug'] for row in result['rows']))
                    tables = sorted([table for table in tables if table.kb.slug in order], key=lambda table: order.index(table.kb.slug))
                # 导航说明不进入事实快照：修改关联不会使已经核实的表格数据失效。
                text = encode(self.relationship_scope.attach(result, [table.kb for table in tables], cap=cap,
                    establish=method == 'lookup' and result.get('total_matched', 0) > 0))
                if method == 'lookup':
                    self.record_snapshot(snapshot)
            except ValueError as exc:
                text = encode({'error': str(exc)[:400]})
            self.remaining -= len(text)
            return text

    def show_value(self, *, field, row_id=None, title='', unit='', result_id='', group=None):
        """Present an existing result without asking the model to copy its value."""
        from .publication import digest
        from .tracker_card_selection import replay_source, selection_result
        with self.lock:
            if self.presentation_remaining < 200:
                return self._budget_notice(presentation=True)
            try:
                if not isinstance(result_id, str) or len(result_id) > 128:
                    raise ValueError('Use an actual result_id returned by tracker_lookup.')
                sources = [item for item in self.evidence if item.get('kind') == 'tracker'
                           and isinstance(item.get('query'), dict) and 'presentation_query' not in item
                           and 'analysis_query' not in item and 'visualization_query' not in item]
                source = next((item for item in reversed(sources) if not result_id or item['result_digest'] == result_id), None)
                if source is None:raise ValueError('First retrieve the relevant data with tracker_lookup, then use its result_id.')
                result = replay_source(self, source['query'], source['response_chars'], source['result_digest'])
                selection = dict(field=field, row_id=row_id, group=group, title=title, unit=unit)
                presented = selection_result(result, source['result_digest'], selection)
                text = encode(presented)
                if len(text) > min(2000, self.presentation_remaining):
                    raise ValueError('Use a shorter card title or source text.')
                snapshot = {'kind': 'tracker', 'source': '追踪表所选答案', 'query': source['query'],
                    'response_chars': source['response_chars'], 'text': text, 'result_digest': digest(text),
                    'presentation_query': {'source_result_digest': source['result_digest'], **selection},
                    'chart': presented['chart']}
                self.record_snapshot(snapshot)
            except (ValueError, TypeError, OverflowError) as exc:
                text = encode({'error': str(exc)[:400]})
            if len(text) > self.presentation_remaining:
                return self._budget_notice(presentation=True)
            self.presentation_remaining -= len(text)
            return text

    def _budget_notice(self, *, presentation=False):
        """Caller holds lock; even exhaustion notices spend the remaining budget."""
        budget = 'presentation_remaining' if presentation else 'remaining'
        remaining = getattr(self, budget)
        message = ('本轮图表与卡片输出额度已用完，请基于实际已生成的图表和已核实结果回答。' if presentation else
            '本轮追踪表查询预览额度已用完；图表与卡片仍有独立额度，可继续用tracker_show_value、tracker_visualize或tracker_analyze的图表输出完成呈现。')
        text = encode({'error': message,
                       'budget_exhausted': True})
        if len(text) > remaining:
            text = encode({'budget_exhausted': True})
            if len(text) > remaining:
                text = '{}' if remaining >= 2 else ''
        setattr(self, budget, remaining - len(text))
        return text

    def error(self, message, *, presentation=False):
        with self.lock:
            budget = 'presentation_remaining' if presentation else 'remaining'
            remaining = getattr(self, budget)
            if remaining < 1200:
                return self._budget_notice(presentation=presentation)
            text = encode({'error': str(message)[:400]})
            setattr(self, budget, remaining - len(text))
            return text

    def tables(self, kb_slug):
        if not isinstance(kb_slug, str) or len(kb_slug) > 200:
            raise ValueError('kb_slug 格式无效。')
        items = TrackerItem.objects.filter(tracker_id=OuterRef('pk'))
        designed = TrackerSheet.objects.filter(tracker_id=OuterRef('pk'), tracker__enabled=True)
        tables = KbTracker.objects.filter(~Q(fields=[]) | Exists(items) | Exists(designed)).select_related(
            'kb__parent', 'kb__archive_policy').order_by('pk')
        if kb_slug:
            kb = KnowledgeBase.objects.select_related('parent').filter(slug=kb_slug).first()
            if kb is None or not self.allowed(kb):
                raise ValueError(f'知识库「{kb_slug}」不存在。')
            own = tables.filter(kb=kb)
            if own.exists():
                tables = own
            else:
                tables = tables.filter(Q(kb__parent=kb) | Q(kb_id=kb.parent_id))
        return [table for table in tables if self.allowed(table.kb)]

    def lookup_fields(self, table):
        from .tracker_subtables import inherited_fields
        return inherited_fields(table)

    def _rows(self, tables, joined=True):
        from .models import Document
        from .tracker_items import active_record_rows
        rows = TrackerRow.objects.filter(tracker__in=tables)
        if self.row_scope is not None:
            return active_record_rows(rows.filter(self.row_scope), joined=joined)
        if self.source_libraries is not None:
            from .tracker_items import rows_in_libraries
            return rows_in_libraries(rows, self.source_libraries, joined=joined)
        members = Document.objects.filter(tracker_item__tracker__in=tables)
        libraries = KnowledgeBase.objects.filter(Q(pk__in=members.values("kb_id")) |
            Q(parent__tracker__in=tables, parent__archive_policy__registry=True)).select_related("parent")
        hidden = [kb.pk for kb in libraries if not self.allowed(kb)]
        if hidden:
            rows = rows.exclude(item_id__in=members.filter(kb_id__in=hidden).values("tracker_item_id"))
        return active_record_rows(rows, joined=joined, project_docs=Document.objects.exclude(kb_id__in=hidden))

    def _counting_rows(self, tables):
        """The rows of _rows() as they are counted and searched for ids.

        Only the tracker's own scope can do without the join; a scope that adds conditions of its own keeps its form.
        """
        if type(self)._rows is not TrackerQuery._rows:
            return self._rows(tables)
        return self._rows(tables, joined=False)

    def _check(self, tables, sheet, question):
        """Recognise a question this reader asked before while the data stood still.

        Whether the data stood still is read from the database's own counters. What this reader may see
        was looked at just now: the tables were resolved for them before this.
        """
        from django.db import DatabaseError, connection
        from . import tracker_counters
        from .publication import digest
        if any(getattr(getattr(t.kb, "archive_policy", None), "registry", False) for t in tables):
            # Membership and durable contributors can change independently of row counters.
            return None
        try:
            if self.source_libraries is not None:
                question['libraries'] = sorted(int(pk) for pk in self.source_libraries.values_list('pk', flat=True))
            asked = digest(encode([self.memo, question]))
            if not tracker_counters.ensure():
                return None
            names = tracker_counters.names_for(tables, sheet)
            counters = tracker_counters.versions(names)
            # A transaction may be looking at writes of its own. A rollback takes their counters back with them,
            # and a later write could count to a number an answer was kept under. Only a transaction that reads
            # the numbers another connection sees committed is trusted; the look is made outside the lock below.
            clean = not connection.in_atomic_block or tracker_counters.committed(names) == counters
        except (DatabaseError, TypeError, ValueError, AttributeError):
            return None
        with _CHECKED_LOCK:
            if not clean:
                CHECKS['replayed'] += 1
                return None
            if len(counters) != len(names):
                missing = set(names).difference(dict(counters))
                if missing.intersection(_HIGHEST):
                    _reset_answers()
                return None
            if any(version < _HIGHEST.get(name, version) for name, version in counters):
                _reset_answers()
            _HIGHEST.update(counters)
            asked = (_KEPT['generation'], asked)
            kept = _CHECKED.get(asked)
            again = kept is not None and kept[0] == counters
            CHECKS['hit' if again else 'replayed'] += 1
        return [kept[1] if again else None, asked, counters]

    def sheet_documents(self, sheet):
        from .tracker_sheets import permitted_docs
        from .models import Document
        scope = Q(kb_id=sheet.tracker.kb_id)
        if sheet.tracker.kb.is_folder:
            scope |= Q(kb__parent_id=sheet.tracker.kb_id)
        docs = permitted_docs(Document.objects.filter(scope))
        if self.source_libraries is not None:
            docs = docs.filter(kb__in=self.source_libraries)
        else:
            members = KnowledgeBase.objects.filter(pk__in=docs.order_by().values('kb_id')).select_related('parent')
            docs = docs.filter(kb_id__in=[kb.pk for kb in members if self.allowed(kb)])
        return docs

    def resolve_sheet(self, kb_slug, sheet_id=CURRENT_SHEET, tables=None):
        if sheet_id is None or (sheet_id is CURRENT_SHEET and (self.row_scope is not None or not kb_slug)):
            return None
        from .tracker_sheets import readable_sheets
        if tables is None:
            tables = self.tables(kb_slug)
        if sheet_id is not CURRENT_SHEET:
            integer(sheet_id, 'sheet_id', 1, 2**63-1)
            in_library = Q(tracker__kb__slug=kb_slug) | Q(tracker__kb__parent__slug=kb_slug)
            sheet = next(readable_sheets(TrackerSheet.objects.filter(in_library, pk=sheet_id)), None)
            if sheet is None or not self.allowed(sheet.tracker.kb):
                raise ValueError('这张自定义表不可用。')
            return sheet
        if any(getattr(getattr(t.kb, "archive_policy", None), "registry", False) for t in tables):
            return None  # Explicit sheet IDs still resolve above.
        sheet = next(readable_sheets(TrackerSheet.objects.filter(tracker__in=tables)), None)
        if sheet:
            owner = sheet.tracker.kb
            if len(tables) != 1 or (owner.slug != kb_slug and (not owner.parent_id or owner.parent.slug != kb_slug)):
                raise ValueError('请用 tracker_preview 查看各表所属的知识库，使用对应的 kb_slug 查询当前设计表。')
        return sheet

    def sheet_progress(self, sheet):
        return dict(sheet.sources.filter(document__in=self.sheet_documents(sheet)).order_by()
                    .values('status').annotate(n=Count('pk')).values_list('status','n'))

    def sheet_data(self, sheet, tables):
        from .tracker_sheets import can_read_definition
        from .tracker_items import item_name_expression
        if not sheet.tracker.enabled or not can_read_definition(sheet):
            raise ValueError('这张自定义表不可用。')
        labels = [f['label'] for f in sheet.definition['fields']]
        if sheet.definition['source'] == 'records':
            rows = self._rows(tables)
            if self.source_libraries is None and self.row_scope is None:
                libraries = KnowledgeBase.objects.filter(documents__tracker_rows__tracker=sheet.tracker).distinct().select_related('parent')
                rows = rows.filter(Q(document__isnull=True) | Q(document__kb_id__in=[kb.pk for kb in libraries if self.allowed(kb)]))
            return rows.annotate(record_title=item_name_expression(),
                library_slug=F('tracker__kb__slug'), record_at=record_time(mapped_time(labels)))
        if self.row_scope is not None:
            raise ValueError('当前记录范围不包含这张自定义表。')
        docs = self.sheet_documents(sheet)
        return (TrackerSheetEntry.objects.filter(source__sheet=sheet, source__status='ready', source__document__in=docs)
                .annotate(tracker_id=Value(sheet.tracker_id), library_slug=Value(sheet.tracker.kb.slug),
                          record_title=F('source__document__original_name'), record_at=F('source__document__created_at'),
                          updated_at=F('source__updated_at'), status=Value('done'), source_sheet=Value(sheet.definition['name']),
                          source_row=F('position'), external_id=Cast('source__document_id', TextField()),
                          event_time_text=Value(None, TextField()), event_time_rule=Value({}, JSONField())))

    def detail_data(self, kb_slug, subtable):
        """Only expose children of the same visible, approved records as a raw tracker query."""
        from .models import TrackerDetail
        from .tracker_subtables import available_details, detail_parents, inherited_fields
        table = next((t for t in self.tables(kb_slug) if t.kb.slug == kb_slug), None)
        spec = next((f for f in available_details(table) if f['label'] == subtable), None)
        if not spec:
            raise ValueError('明细子表不可用，请用所属库的 kb_slug 和 tracker_preview 返回的子表名称。')
        inherited = inherited_fields(table)
        labels = [f['label'] for f in spec['fields']] + inherited
        day = spec.get('date_field', '')
        parents = detail_parents(table, self._rows([table]).filter(status='done'))
        rows = (TrackerDetail.objects.filter(label=subtable, row_id__in=parents.order_by().values('pk'))
                .annotate(tracker_id=F('row__tracker_id'), library_slug=Value(kb_slug),
                          record_title=Coalesce('row__item__name', 'row__document__original_name',
                                                'row__external_id', output_field=TextField()),
                          updated_at=F('row__updated_at'), status=F('row__status'),
                          record_at=Coalesce('row__event_at','row__updated_at'),
                          source_sheet=F('label'), source_row=F('position'),
                          external_id=F('row__external_id'), event_time_text=F('row__event_time_text'),
                          event_time_rule=F('row__event_time_rule')))
        return rows, labels, day if day in inherited else ''

    def preview(self, kb_slug='', offset=0, field_offset=0, cap=RESPONSE_CHARS, subtable=''):
        integer(offset, 'offset', 0, 1000000)
        integer(field_offset, 'field_offset', 0, 10000)
        tables = self.tables(kb_slug)
        result = {'kind': 'tracker_preview', 'total_tables': len(tables), 'tables': [], 'next_offset': None,
                  'notice': '样例仅帮助理解字段，不代表全量数据。正式查询请使用 tracker_lookup；默认只查已完成记录。'}
        from .tracker_subtables import available_details
        if subtable:
            rows, labels, day = self.detail_data(kb_slug, subtable)
        for table in tables[offset:offset+3]:
            sheet = None if subtable else self.resolve_sheet(table.kb.slug, tables=[table])
            types = {f['label']: f.get('type', 'text') for f in sheet.definition['fields']} if sheet else {}
            details = {f['label']:f for f in available_details(table)}
            if subtable:
                types = {f['label']:f.get('type', 'text') for f in details[subtable]['fields']}
            else:
                labels = list(types) if sheet else self.lookup_fields(table)
                rows = (self.sheet_data(sheet, [table]) if sheet else
                        self._rows([table]).annotate(record_at=record_time(mapped_time(labels))))
            if sheet or subtable:
                from django.utils.timezone import get_default_timezone
                from .tracker_sheets import business_date_field
                from .tracker_sheet_analysis import with_business_date
                if sheet:
                    day = business_date_field(sheet.definition)
                rows = with_business_date(rows, day, get_default_timezone())
            stats = rows.aggregate(total=Count('pk'), completed=Count('pk', filter=Q(status='done')),
                                   data_from=Min('record_at', filter=Q(status='done')),
                                   data_to=Max('record_at', filter=Q(status='done')))
            if (sheet or subtable) and day:
                for bound in ('data_from', 'data_to'):
                    if stats[bound]:
                        stats[bound] = stats[bound].astimezone(get_default_timezone()).date()
            sample = list(rows.filter(status='done').order_by(F('record_at').desc(nulls_last=True), '-pk').values('id', 'values')[:2])
            fields = [{'label': label} for label in labels[field_offset:field_offset+40]]
            info = {'kb_slug': table.kb.slug, 'name': table.kb.name, 'enabled': table.enabled,
                    'query_mode': 'table' if table.kb.table_query else 'tracker',
                    'row_count': stats['total'], 'completed_rows': stats['completed'], 'field_count': len(labels),
                    'data_from': stats['data_from'].isoformat() if stats['data_from'] else None,
                    'data_to': stats['data_to'].isoformat() if stats['data_to'] else None,
                    'fields': [{'name': f['label'], 'sample_types': sorted({type(row['values'][f['label']]).__name__
                        for row in sample if f['label'] in row['values']})} for f in fields],
                    'next_field_offset': field_offset+len(fields) if field_offset+len(fields)<len(labels) else None,
                    'samples': [{'row_id': row['id'], 'values': {f['label']: cell(row['values'].get(f['label']), 100)
                                 for f in fields[:6]}} for row in sample]}
            if subtable:
                info.update(subtable=subtable, date_field=day, parent_key='$parent_id')
                for field in info['fields']:
                    field['type'] = types.get(field['name'], 'date' if field['name']==day else 'text')
            elif details:
                info['subtables'] = list(details)
            if sheet:
                info['current_sheet'] = {'sheet_id': sheet.pk, 'name': sheet.definition['name'],
                                         'grain': sheet.definition['grain'], 'date_field': day}
                for field in info['fields']:
                    field['type'] = types[field['name']]
                if sheet.definition['source'] == 'documents':
                    progress = self.sheet_progress(sheet)
                    info.update(source_files=progress, all_files_ready=all(k == 'ready' for k in progress))
            candidate = {**result, 'tables': result['tables']+[info]}
            if len(encode(candidate)) > cap-300:
                break
            result = candidate
        consumed = len(result['tables'])
        result['next_offset'] = offset+consumed if offset+consumed<len(tables) else None
        result['truncated'] = result['next_offset'] is not None
        if tables[offset:] and not consumed:
            raise ValueError('字段配置过长，请指定一个知识库或使用 field_offset 分段查看字段。')
        return result

    def lookup(self, kb_slug='', query='', columns=None, filters=None, order_by=None, metrics=None,
               group_by=None, limit=20, offset=0, status='done', cell_chars=CELL_CHARS, cap=RESPONSE_CHARS,
               _export=False, _matching_ids=False, presentation='text', card_title='', unit='',
               card_field='', card_row_id=None, presentation_version=1, sheet_id=CURRENT_SHEET, _row_ids=None, _view_order=None,
               subtable=''):
        if presentation not in ('auto', 'text'):
            raise ValueError('presentation 使用 auto 或 text。')
        if not isinstance(card_title, str) or len(card_title) > 160 or not isinstance(unit, str) or len(unit) > 40:
            raise ValueError('card_title 最多160字符，unit 最多40字符。')
        if (not isinstance(card_field, str) or len(card_field) > 500
                or card_row_id is not None and (isinstance(card_row_id, bool) or not isinstance(card_row_id, int) or card_row_id < 1)
                or type(presentation_version) is not int or presentation_version not in (1, 2)):
            raise ValueError('Card field, row selection or presentation version is invalid.')
        selected_columns = columns
        data_cap = cap - 600 if presentation_version == 2 and presentation == 'auto' and cap >= 2400 else cap

        source_progress = None
        def present(result):
            if source_progress is not None:
                result['source_files'] = source_progress
                result['all_files_ready'] = not any(n for key,n in source_progress.items() if key != 'ready')
                if not result['all_files_ready']:
                    result['notice'] += ' 部分原文件尚未整理成功，这些文件未计入本次结果。'
            if presentation != 'auto' or status != 'done' or _export or _matching_ids:
                return result
            from .value_cards import attach_value_card
            presented = attach_value_card(result, columns=selected_columns, metrics=metrics,
                group_by=group_by, order_by=order_by, limit=limit, offset=offset,
                title=card_title, unit=unit, cap=cap, field=card_field, row_id=card_row_id,
                infer=presentation_version == 2)
            if presentation_version == 2 and 'chart' not in presented:
                candidate = {**presented, 'presentation_notice':
                    'Select the relevant returned field/row with tracker_show_value in this response. '
                    'Context columns do not prevent cards. For full statistics or trends use tracker_analyze/tracker_visualize.'}
                if len(encode(candidate)) <= cap - 100:presented = candidate
            return presented

        integer(limit, 'limit', 1, 50000 if _export else 100)
        integer(offset, 'offset', 0, 1000000)
        integer(cell_chars, 'cell_chars', 80, 8000)
        if not isinstance(query, str) or len(query)>300:
            raise ValueError('query 最多300字符。')
        query = query.strip()
        if status not in ('done', 'proposed', 'pending', 'running', 'failed', 'all'):
            raise ValueError('status 无效，默认 done，仅检索已完成记录。')
        tables = self.tables(kb_slug)
        declared = {table.pk: self.lookup_fields(table) for table in tables}
        table_fields = {key:set(names) for key,names in declared.items()}
        labels = list(dict.fromkeys(label for names in declared.values() for label in names))
        if not tables:
            raise ValueError('范围内没有追踪表，请先调用 tracker_preview。')
        from .tracker_items import item_name_expression
        mapped = Q(pk__in=[])
        for table_id, fields in table_fields.items():
            mapped |= Q(tracker_id=table_id) & mapped_time(fields)
        if subtable and sheet_id is not CURRENT_SHEET and sheet_id is not None:
            raise ValueError('明细子表按所属库查询，不能同时指定 sheet_id。')
        sheet = None if subtable else self.resolve_sheet(kb_slug, sheet_id, tables)
        if (sheet is None and sheet_id is CURRENT_SHEET and self.row_scope is None and _row_ids is None
                and not _matching_ids and not _export and len(tables) == 1 and tables[0].kb.slug == kb_slug
                and columns):
            from .tracker_subtables import detail_selection
            name, columns = detail_selection(tables[0], columns, subtable)
            if name and not subtable:
                # A parent id must never be reinterpreted as an unrelated detail id.
                if any(isinstance(rule, dict) and rule.get('field') == '$row_id'
                       for rules in (filters, order_by, metrics, group_by) if isinstance(rules, list) for rule in rules):
                    raise ValueError(f'请用 subtable="{name}"，按 $parent_id 指定主记录，$row_id 表示明细行。')
                subtable = name
            selected_columns = columns
        # Tracker records name their tracker in a column; a designed sheet names it in a value.
        record_rows = not subtable and (sheet is None or sheet.definition['source'] == 'records')

        def titled(query):
            """The columns a returned row needs."""
            if sheet is None:
                return query.annotate(record_title=item_name_expression(), record_at=record_time(mapped),
                                      library_slug=F('tracker__kb__slug'))
            return query.annotate(record_title=item_name_expression(), library_slug=F('tracker__kb__slug'),
                                  record_at=record_time(mapped_time(labels)))

        check = None
        if (not subtable and self.memo is not None and self.row_scope is None and _row_ids is None and not _matching_ids
                and cap <= CHECKED_LARGEST):
            check = self._check(tables, sheet, {
                'kb_slug': kb_slug, 'query': query, 'columns': columns, 'filters': filters, 'order_by': order_by,
                'metrics': metrics, 'group_by': group_by, 'limit': limit, 'offset': offset, 'status': status,
                'export': bool(_export), 'view_order': _view_order,
                'cell_chars': cell_chars, 'cap': cap, 'presentation': presentation, 'card_title': card_title, 'unit': unit,
                'card_field': card_field, 'card_row_id': card_row_id, 'presentation_version': presentation_version,
                'sheet': 'current' if sheet_id is CURRENT_SHEET else sheet_id})
            if check is not None and check[0] is not None:
                return json.loads(check[0])
        if subtable:
            detail_rows, labels, day = self.detail_data(kb_slug, subtable)
            if day:
                from django.utils.timezone import get_default_timezone
                from .tracker_sheet_analysis import with_business_date
                detail_rows = with_business_date(detail_rows, day, get_default_timezone())
            table_fields = {tables[0].pk: set(labels)}
            rows = RowSet(detail_rows)
        elif sheet is not None:
            labels = [f['label'] for f in sheet.definition['fields']]
            table_fields = {sheet.tracker_id: set(labels)}
            rows = RowSet(self.sheet_data(sheet, [sheet.tracker]))
        else:
            # Counting and finding ids need neither the record time, which is worked out for each row, nor the title.
            rows = RowSet(titled(self._rows(tables)), self._counting_rows(tables))
        if status != 'all':
            rows = rows.filter(status=status)
        if _row_ids is not None:
            rows = rows.filter(pk__in=_row_ids)
        aliases = {}

        def expression(field, kind='text'):
            nonlocal rows
            metadata = {'$row_id':'id', '$source_id':'external_id', '$updated_at':'updated_at', '$record_time':'record_at',
                        '$status':'status', '$document_name':'record_title',
                        '$source_sheet':'source_sheet', '$source_row':'source_row'}
            if subtable:
                metadata['$parent_id'] = 'row_id'
            if not isinstance(field,str) or field not in labels and field not in metadata:
                raise ValueError(f'未知字段「{str(field)[:100]}」，请先用 tracker_preview 查看实际字段。')
            if kind not in ('text', 'number', 'date'):
                raise ValueError('type 仅支持 text、number、date。')
            key = (field, kind)
            if key in aliases:
                return aliases[key]
            raw = f'tq_{len(aliases)}_raw'
            if field in metadata:
                if sheet is None and not subtable:
                    # Counting needs the record time and the record title only when a question asks about them.
                    if metadata[field] == 'record_at':
                        rows = RowSet(rows.full, rows.light.annotate(record_at=record_time(mapped)))
                    elif metadata[field] == 'record_title':
                        rows = RowSet(rows.full, rows.light.annotate(record_title=item_name_expression()))
                value = Cast(F(metadata[field]), TextField())
            else:
                # A label visible in one tracker must not expose the same label
                # hidden in another tracker in a folder-wide query.
                visible_trackers = [pk for pk, fields in table_fields.items() if field in fields]
                value = Case(When(tracker_id__in=visible_trackers, then=TrackerText(field, 'values')),
                             default=Value(None), output_field=TextField())
            rows = rows.annotate(**{raw: value})
            alias = f'tq_{len(aliases)}_value'
            if kind == 'number':
                value = Case(When(**{raw+'__regex': NUMERIC}, then=Cast(F(raw), FloatField())), default=Value(None), output_field=FloatField())
            elif kind == 'date':
                value = Substr(F(raw), 1, 10)
            else:
                value = Cast(F(raw),TextField())
            rows = rows.annotate(**{alias: value})
            aliases[key] = alias
            return alias

        def scalar(value, kind):
            if kind == 'number':
                if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                    raise ValueError('数值过滤需要有限数字。')
                value = float(value)
                if not math.isfinite(value):
                    raise ValueError('数值过滤需要有限数字。')
            elif kind == 'date':
                if not isinstance(value, str) or date.fromisoformat(value).isoformat()!=value:
                    raise ValueError('日期过滤使用 YYYY-MM-DD。')
            elif not isinstance(value, (str, int, float, bool)) or len(str(value))>500:
                raise ValueError('文本过滤值过长或格式无效。')
            elif isinstance(value,bool):
                value = 'true' if value else 'false'
            return value

        if query.strip():
            if len(labels)>80:
                raise ValueError('跨库关键词查询涉及过多字段，请指定更小的 kb_slug 或使用 filters 精确筛选。')
            if sheet is None and not subtable:
                # The record title is looked up only for a keyword.
                rows = RowSet(rows.full, rows.light.annotate(record_title=item_name_expression()))
            condition = Q(record_title__icontains=query) | Q(external_id__icontains=query)
            if (record_rows or subtable) and any(table_fields.values()):
                rows = rows.annotate(tq_keyword=ValueKeyword(table_fields, query))
                condition |= Q(tq_keyword=1)
            else:
                for label in labels:
                    condition |= Q(**{expression(label)+'__icontains': query})
            rows = rows.filter(condition)
        if filters is not None and (not isinstance(filters, list) or len(filters)>12):
            raise ValueError('filters 最多12个条件，条件之间为 AND。')
        for rule in filters or []:
            if not isinstance(rule, dict) or not rule.keys()<={'field','op','value','type'}:
                raise ValueError('过滤条件使用 field/op/value/type。')
            op = rule.get('op', 'eq')
            kind = filter_type(rule)
            alias = expression(rule.get('field'), kind)
            value = rule.get('value')
            if op in ('in', 'between'):
                if not isinstance(value, list) or not 1<=len(value)<=50 or op=='between' and len(value)!=2:
                    raise ValueError('in 需要1至50个值，between 需要两个边界值。')
                values = [scalar(v, kind) for v in value]
                if op=='between' and values[0]>values[1]:
                    raise ValueError('between 的开始值不能大于结束值。')
                rows = rows.filter(**{alias+('__in' if op=='in' else '__range'): values})
            elif op=='is_empty':
                if not isinstance(value, bool):
                    raise ValueError('is_empty 的 value 必须为布尔值。')
                test = Q(**{alias+'__isnull':True}) | Q(**{alias:''}) if kind!='number' else Q(**{alias+'__isnull':True})
                rows = rows.filter(test if value else ~test)
            elif op in ('eq','ne','contains','gt','gte','lt','lte'):
                if op=='contains' and kind!='text':
                    raise ValueError('contains 仅用于文本。')
                test = Q(**{alias+'__'+{'eq':'exact','ne':'exact','contains':'icontains'}.get(op, op):scalar(value, kind)})
                rows = rows.filter(~test if op=='ne' else test)
            else:
                raise ValueError('op 支持 eq/ne/contains/in/between/gt/gte/lt/lte/is_empty。')
        if _matching_ids:
            # Internal SQL subquery for analysis filters. Never materialize IDs
            # or expose an unbounded row result to the model.
            return rows.light.order_by().values('pk')
        if sheet and sheet.definition['source'] == 'documents':
            source_progress = self.sheet_progress(sheet)
        applied = {'kb_slug':kb_slug, 'query':query, 'filters':filters or [], 'status':status,
                   'metrics':metrics or [], 'group_by':group_by or []}
        if sheet:
            applied['sheet_id'] = sheet.pk
        if subtable:
            applied.update(subtable=subtable, date_field=day)
        if metrics or group_by:
            answer = present(self.summary(expression, lambda: rows.light, rows.light.count(), metrics, group_by, limit, offset, cap, applied,
                                          exporting=_export, sheet=sheet, detail_fields=labels if subtable else ()))
            if check is not None:
                keep_answer(check[1], check[2], encode(answer))
            return answer
        if columns is None:
            columns = labels[:6]
            if '采集日期' in labels and '采集日期' not in columns:
                columns = columns+['采集日期']
        if (not isinstance(columns, list) or len(columns) > 12 or (labels and not columns)
                or any(not isinstance(c,str) or c not in labels for c in columns)):
            raise ValueError('columns 必须选择1至12个实际字段。')
        if order_by is not None and (not isinstance(order_by, list) or len(order_by)>3):
            raise ValueError('order_by 最多3个排序字段。')
        ordering = []
        for rule in order_by or []:
            if not isinstance(rule, dict) or not rule.keys()<={'field','type','direction'} or rule.get('direction','asc') not in ('asc','desc'):
                raise ValueError('排序使用 field、type 和 direction（asc/desc）。')
            alias = expression(rule.get('field'), rule.get('type','text'))
            ordering.append(F(alias).desc(nulls_last=True) if rule.get('direction')=='desc' else F(alias).asc(nulls_last=True))
        page, total = rows.full.order_by(*(ordering or [F('record_at').desc(nulls_last=True)]), '-pk'), None
        candidate_page = None
        if _view_order:
            from .table_order import order_scalar
            name, desc = _view_order
            if name.startswith('field:') and name[6:] in labels:
                alias = expression(name[6:])  # Applies each tracker's visible-field selection.
                page = order_scalar(rows.full, alias, desc, 'pk')
            elif name in ('time', 'title'):
                expr = (F('record_at') if name == 'time' else
                        Coalesce(F('record_title'), Cast('external_id', TextField()), output_field=TextField()))
                page = page.order_by(expr.desc(nulls_last=True) if desc else expr.asc(nulls_last=True), 'pk')
            else:
                raise ValueError('请选择有效的排序字段。')
        elif not ordering and record_rows and status != 'all' and 2 * len(table_fields) * (offset + limit) <= ORDERED_IDS:
            ids = None
            if query.strip() or filters:
                # A keyword or a filter usually leaves few rows. Their ids are read in one pass, which counts them too.
                found = list(rows.light.order_by().values_list('pk', flat=True)[:ORDERED_IDS + 1])
                if len(found) <= ORDERED_IDS:
                    ids, total = found, len(found)
            if ids is None:
                ids = newest_ids(rows.light, [(pk, mapped_time(fields)) for pk, fields in table_fields.items()], offset + limit)
            # A worker may change a record after the IDs are selected. Recheck the scope on the page we return.
            candidate_page = page.filter(pk__in=ids)
        if total is None:
            total = rows.light.count()
        fields = ('id', 'tracker_id', 'library_slug', 'status', 'updated_at', 'record_at', 'event_time_text',
                  'event_time_rule', 'external_id', 'record_title', 'source_sheet', 'source_row', 'values')
        if subtable:
            fields += ('row_id',)
        selected = candidate_page if candidate_page is not None else page
        records = selected.values(*fields)[offset:offset+limit]
        if candidate_page is not None and len(records) < min(limit, max(0, total - offset)):
            # A candidate disappeared or stopped matching. Refill from the current
            # filtered rows so pagination can still reach the remaining records.
            total = rows.light.count()
            records = page.values(*fields)[offset:offset+limit]
        result = {'kind':'tracker_rows', 'applied_query':applied, 'total_matched':total, 'columns':columns, 'unselected_columns':len(set(labels)-set(columns)),
                  'offset':offset, 'rows':[], 'has_more':False, 'next_offset':None,
                  'notice':'只返回本页；truncated 标记表示单元格省略，不能据此声称拿到完整内容。待确认记录不是已批准事实。'}
        for row in records:
            record = {'row_id':row['id'], 'kb_slug':row['library_slug'], 'status':row['status'],
                      'updated_at':row['updated_at'].isoformat(), 'source_id':cell(row['external_id'],200),
                      'document_name':cell(row['record_title'] or '',200),
                      'source_sheet':row['source_sheet'], 'source_row':row['source_row'],
                      'values':{column:cell(row['values'].get(column), cell_chars) for column in columns
                                if column in table_fields[row['tracker_id']]}}
            if subtable:
                record['parent_id'] = row['row_id']
                record['record_at'] = row['record_at'].isoformat() if row['record_at'] else None
            elif row['event_time_text'] is not None and row['event_time_rule'].get('field') in table_fields[row['tracker_id']]:
                record['record_time'] = row['event_time_text']
                record['record_at'] = row['record_at'].isoformat() if row['record_at'] else None
            if len(encode({**result, 'rows':result['rows']+[record]}))>data_cap-300:
                break
            result['rows'].append(record)
        consumed = len(result['rows'])
        result['has_more'] = offset+consumed<total
        result['next_offset'] = offset+consumed if consumed and result['has_more'] else None
        if not consumed and offset<total:
            result['notice'] = '本页字段过长，未返回记录；请选择更少 columns，或使用 metrics 在数据库统计。'
        answer = present(result)
        if check is not None:
            keep_answer(check[1], check[2], encode(answer))
        return answer

    @staticmethod
    def summary(expression, get_rows, total, metrics, group_by, limit, offset, cap, applied, *, exporting=False, sheet=None, detail_fields=()):
        """所有过滤后记录参与数据库汇总，分页仅限制返回的分组，不影响统计。"""
        metrics = metrics or [{'op':'count','as':'count'}]
        applied = {**applied,'metrics':metrics}
        group_by = group_by or []
        if not isinstance(metrics,list) or not 1<=len(metrics)<=6 or not isinstance(group_by,list) or len(group_by)>3:
            raise ValueError('metrics 支持1至6项，group_by 最多3项。')
        aggregates = {}; names = {}; groups = {}; numeric = {}
        types = {f['label']: f.get('type') for f in sheet.definition['fields']} if sheet else {}
        if applied.get('subtable') and applied.get('date_field'):
            types[applied['date_field']] = 'date'
        for i, rule in enumerate(metrics):
            if not isinstance(rule,dict) or not rule.keys()<={'op','field','as'}:
                raise ValueError('metrics 使用 op/field/as。')
            op = rule.get('op'); name = rule.get('as', op)
            if not isinstance(name,str) or not 1<=len(name)<=80 or name in names.values():
                raise ValueError('统计结果名称需要唯一，最多80字符。')
            alias = f'metric_{i}'; names[alias] = name
            if op=='count' and not rule.get('field'):
                aggregates[alias] = Count('pk')
            elif op=='distinct_count':
                field = expression(rule.get('field'))
                aggregates[alias] = Count(field, distinct=True, filter=~Q(**{field:''}))
            elif op in ('min', 'max') and isinstance(rule.get('field'), str) and types.get(rule['field']) in ('date', 'time'):
                from .tracker_sheets import temporal_value
                from django.db import connections
                from django.db.models import Func
                kind = types[rule['field']]
                conn = connections[get_rows().db]
                conn.ensure_connection()
                conn.connection.create_function('tracker_sheet_temporal', 2, temporal_value, deterministic=True)
                value = Func(F(expression(rule['field'])), Value(kind), function='tracker_sheet_temporal', output_field=TextField())
                aggregates[alias] = (Min if op == 'min' else Max)(value)
            elif op in ('sum','avg','min','max'):
                field = expression(rule.get('field'), 'number')
                aggregates[alias] = {'sum':Sum,'avg':Avg,'min':Min,'max':Max}[op](field)
                numeric[alias+'_valid'] = Count(field)
            else:
                raise ValueError('统计支持 count、distinct_count、sum、avg、min、max。')
        for i, rule in enumerate(group_by):
            if not isinstance(rule,dict) or not rule.keys()<={'field','period'} or rule.get('period','value') not in ('value','day','month','year'):
                raise ValueError('group_by 使用 field 和 period（value/day/month/year）。')
            if rule.get('field') in [label for label,_ in groups.values()]:
                raise ValueError('group_by 不要重复同一字段；按 month 分组的结果已包含年份。')
            field = expression(rule.get('field'), 'date' if rule.get('period','value')!='value' else 'text')
            groups[f'group_{i}'] = (rule['field'], Substr(F(field),1,{'day':10,'month':7,'year':4}[rule['period']])
                                  if rule.get('period','value')!='value' else F(field))
        if applied.get('subtable') and numeric:
            # A numeric value only has meaning within its unit. Counts are dimensionless.
            unit = next((f for f in detail_fields if f.strip().casefold() in
                         {"单位", "计量单位", "检测单位", "unit", "units"}), None)
            if unit and unit not in {label for label, _ in groups.values()}:
                alias = Coalesce(Trim(F(expression(unit))), Value(''), output_field=TextField())
                grouping = {key: val[1] for key, val in groups.items()}
                by_unit = get_rows().order_by().annotate(**grouping)
                if grouping:
                    by_unit = by_unit.values(*grouping).annotate(n_units=Count(alias, distinct=True))
                    mixed = by_unit.filter(n_units__gt=1).exists()
                else:
                    mixed = by_unit.aggregate(n=Count(alias, distinct=True))['n'] > 1
                if mixed:
                    raise ValueError(f'明细包含不同单位，请按「{unit}」筛选或分组后统计。')
        rows = get_rows()
        result = {'kind':'tracker_summary', 'applied_query':applied, 'total_matched':total, 'offset':offset, 'groups':[],
                  'total_groups':1, 'has_more':False, 'next_offset':None,
                  'notice':'统计覆盖所有匹配记录；数值统计排除空值和非数值，valid_numeric_values 给出各指标实际参与条数。'}
        if not groups:
            value = rows.aggregate(**aggregates, **numeric)
            result['groups'] = [{'metrics':{name:cell(value[key]) for key,name in names.items()},
                                 'valid_numeric_values':{names[key[:-6]]:value[key] for key in numeric}}]
            return result
        grouped = rows.order_by().annotate(**{key:val[1] for key,val in groups.items()}).values(*groups).annotate(**aggregates,**numeric).order_by(*groups)
        result['total_groups'] = grouped.count()
        used = 0
        for value in grouped[offset:offset+limit].iterator(chunk_size=1000):
            record = {'by':{label:value[key] if exporting else cell(value[key]) for key,(label,_) in groups.items()},
                      'metrics':{name:cell(value[key]) for key,name in names.items()},
                      'valid_numeric_values':{names[key[:-6]]:value[key] for key in numeric}}
            # Full exports use a linear size check and preserve group labels.
            # Interactive/tool responses retain their small, paginated budget.
            used += len(encode(record))
            if exporting and used > cap:
                raise ValueError('导出数据过大，请缩小日期范围或减少分组。')
            if not exporting and len(encode({**result,'groups':result['groups']+[record]}))>cap-300:
                break
            result['groups'].append(record)
        consumed = len(result['groups'])
        result['has_more'] = offset+consumed<result['total_groups']
        result['next_offset'] = offset+consumed if consumed and result['has_more'] else None
        return result


def validate_snapshot(snapshot, user):
    """发布前在当前权限下重放相同只读查询；数据/统计/权限变化时拒绝旧结果。"""
    from .access import kb_accessible
    from .publication import digest
    if not getattr(user,'is_active',False) or not isinstance(snapshot, dict) or snapshot.get('kind')!='tracker':
        return False
    if 'presentation_query' in snapshot:
        from .tracker_card_selection import validate_selection
        return validate_selection(snapshot, lambda kb: kb_accessible(user, kb), memo=('card', reader(user)))
    if 'analysis_query' in snapshot:
        from .analysis_exports import validate_analysis_snapshot
        return validate_analysis_snapshot(snapshot, user)
    if 'visualization_query' in snapshot:
        from .tracker_visualizations import validate_visualization_snapshot
        return validate_visualization_snapshot(snapshot, user)
    params = snapshot.get('query')
    cap = snapshot.get('response_chars')
    text = snapshot.get('text')
    if (not isinstance(params,dict) or not params.get('kb_slug') or
            isinstance(cap,bool) or not isinstance(cap,int) or not 1200<=cap<=RESPONSE_CHARS or
            not isinstance(text,str) or len(text)>cap or digest(text)!=snapshot.get('result_digest')):
        return False
    try:
        from .access import kb_q
        service = TrackerQuery(lambda kb: kb_accessible(user, kb),
                               source_libraries=KnowledgeBase.objects.filter(kb_q(user)), memo=('tracker', reader(user)))
        result = service.lookup(cap=cap, **{'sheet_id': None, **params})
        return (digest(encode(result))==snapshot['result_digest']
                and snapshot.get('chart') == result.get('chart'))
    except (ValueError, TypeError, OverflowError):
        return False
