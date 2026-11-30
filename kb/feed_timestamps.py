"""自动任务的业务时间。原始字段、采集批次时间和行编辑版本独立保存。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db import transaction
from django.db.models import Case, DateTimeField, F, Q, When
from django.utils import timezone

from . import access
from .models import ConnectorDraft, KnowledgeFeed, TrackerRow

TOKENS = {'YYYY': '%Y', 'yyyy': '%Y', 'YY': '%y', 'yy': '%y', 'MM': '%m', 'DD': '%d', 'dd': '%d',
          'HH': '%H', 'hh': '%I', 'mm': '%M', 'ss': '%S', 'SSSSSS': '%f', 'SSS': '%f',
          'ZZ': '%z', 'Z': '%z', 'A': '%p'}
PARTS = re.compile('|'.join(map(re.escape, sorted(TOKENS, key=len, reverse=True))))
ALLOWED_DIRECTIVES = set('YymdHIMSfpz')
UNITS = {'unix_s', 'unix_ms'}
TIME_FIELDS = ('event_at', 'event_time_text', 'event_time_rule')


@lru_cache(maxsize=256)
def pattern(fmt, *, output=False):
    if not isinstance(fmt, str) or not 1 <= len(fmt) <= 64 or any(ord(c) < 32 for c in fmt):
        raise ValueError('时间格式无效或过长。')
    if fmt in UNITS or fmt == 'iso' or (not output and fmt == 'auto'):
        return fmt
    if '%' in fmt:
        if re.search(r'%(?![YymdHIMSfpz])', fmt):
            raise ValueError('时间格式中含有不支持的 % 指令。')
        result = fmt
    else:
        literals = PARTS.sub('', fmt).replace('T', '')
        if re.search(r'[A-Za-z0-9%]', literals):
            raise ValueError('请使用 YYYY-MM-DD HH:mm:ss 等明确的时间格式。')
        result = PARTS.sub(lambda m: ('{ms}' if m[0] == 'SSS' and output else
                                     '{offset}' if m[0] == 'Z' and output else TOKENS[m[0]]), fmt)
    if ('{' in fmt or '}' in fmt or
            not any('%' + c in result for c in ALLOWED_DIRECTIVES)):
        raise ValueError('请指定有效的日期或时间格式。')
    if not output and not all(any('%' + token in result for token in group) for group in ('Yy', 'm', 'd')):
        raise ValueError('输入格式需要包含年、月、日。')
    return result


def _epoch(value, unit):
    numeric = Decimal(value)
    if not numeric.is_finite() or numeric.copy_abs() >= (Decimal('3e14') if unit == 'unix_ms' else Decimal('3e11')):
        raise ValueError
    micros = numeric * (1000 if unit == 'unix_ms' else 1000000)
    return datetime(1970, 1, 1, tzinfo=dt_timezone.utc) + timedelta(microseconds=int(micros))


def _auto_date(text):
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    match = re.fullmatch(r'(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})日?(.*)', text)
    if match:
        year, month, day = map(int, match.groups()[:3])
    else:
        match = re.fullmatch(r'(\d{1,2})[-./](\d{1,2})[-./](\d{4})(.*)', text)
        if not match:
            raise ValueError
        first, second, year = map(int, match.groups()[:3])
        if first <= 12 and second <= 12 and first != second:
            raise ValueError('日月顺序需要明确的输入格式。')
        day, month = (first, second) if first > 12 else (second, first)
    tail = match[4].strip()
    if tail.startswith('T'):
        tail = tail[1:]
    return datetime.fromisoformat(f'{year:04d}-{month:02d}-{day:02d}' + ('T' + tail if tail else ''))


def _parse(raw, rule):
    text = str(raw).strip()
    if len(text) > 160:
        raise ValueError
    fmt = pattern(rule['input_format'])
    if fmt == 'auto' and re.fullmatch(r'-?\d{10}(?:\.\d+)?|-?\d{13}', text):
        fmt = 'unix_ms' if len(text.lstrip('-').split('.')[0]) == 13 else 'unix_s'
    if fmt in UNITS:
        stamp = _epoch(text, fmt)
    elif fmt in ('iso', 'auto'):
        stamp = _auto_date(text) if fmt == 'auto' else datetime.fromisoformat(text)
    else:
        stamp = datetime.strptime(text, fmt)
    if stamp.tzinfo is None:
        zone = ZoneInfo(rule['source_timezone'])
        stamp = stamp.replace(tzinfo=zone)
        if (stamp.utcoffset() != stamp.replace(fold=1).utcoffset() or
                stamp.astimezone(dt_timezone.utc).astimezone(zone).replace(tzinfo=None) != stamp.replace(tzinfo=None)):
            raise ValueError('当地时间缺失或有歧义')
    return stamp.astimezone(dt_timezone.utc)


def _format(stamp, rule):
    fmt = pattern(rule['output_format'], output=True)
    local = stamp.astimezone(ZoneInfo(rule['timezone']))
    if fmt == 'iso':
        return local.isoformat()
    if fmt in UNITS:
        delta = stamp - datetime(1970, 1, 1, tzinfo=dt_timezone.utc)
        return str(delta // timedelta(milliseconds=1) if fmt == 'unix_ms' else delta // timedelta(seconds=1))
    offset = local.strftime('%z')
    return local.strftime(fmt).replace('{ms}', f'{local.microsecond // 1000:03d}').replace('{offset}', offset[:3]+':'+offset[3:])


def time_values(values, rule):
    """None 表示沿用系统时间，空字符串表示配置了字段，但该行无法转换。"""
    if not rule:
        return dict(event_at=None, event_time_text=None, event_time_rule={})
    raw = values.get(rule['field'])
    stamp, display = None, ''
    if isinstance(raw, (str, int, float)) and not isinstance(raw, bool) and str(raw).strip():
        try:
            stamp = _parse(raw, rule)
            display = _format(stamp, rule)
        except (ValueError, TypeError, OverflowError, InvalidOperation, OSError, re.error):
            stamp = None
    return dict(event_at=stamp, event_time_text=display, event_time_rule=rule)


def display_time(row, fields):
    return row.event_time_text if row.event_time_rule.get('field') in fields else None


def mapped_time(selected=None):
    mapped = Q(event_time_text__isnull=False)
    if selected is not None:
        mapped &= Q(event_time_rule__field__in=list(selected))
    return mapped


def record_time(mapped, fallback=None):
    return Case(When(mapped, then=F('event_at')), default=F('updated_at') if fallback is None else fallback,
                output_field=DateTimeField())


def time_range(mapped, *, first=None, last=None):
    def bounds(prefix):
        return {prefix + suffix: value for suffix, value in (('__gte', first), ('__lt', last)) if value is not None}
    if first is None and last is None:
        return Q()
    return (mapped & Q(**bounds('event_at'))) | (~mapped & Q(**bounds('updated_at')))


def fields_for(feed):
    from .active_fields import visible_fields
    tracker = getattr(feed.kb, 'tracker', None)
    if tracker:
        return visible_fields(feed.kb, tracker)
    return [field['label'] for field in feed.adapter_spec.get('body_fields', []) if field.get('label')]


def normalize(feed, field, input_format='auto', output_format='YYYY-MM-DD HH:mm:ss', timezone_name='', source_timezone=''):
    if field == '':
        return {}
    if field not in fields_for(feed):
        raise ValueError('请选择此任务追踪表中已保存且可见的字段。')
    zone = timezone_name or feed.timezone
    for name in (zone, source_timezone or zone):
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ValueError('请选择有效的 IANA 时区，例如 Asia/Shanghai。') from None
    parsed = pattern(input_format)
    pattern(output_format, output=True)
    if parsed not in ('iso', 'auto', *UNITS):
        try:
            reference = datetime(2024, 11, 23, 16, 35, 42, tzinfo=dt_timezone.utc)
            datetime.strptime(reference.strftime(parsed), parsed)
        except (re.error, ValueError, TypeError):
            raise ValueError('输入格式中的日期或时间指令组合无效。') from None
    rule = dict(field=field, input_format=input_format, output_format=output_format,
                timezone=zone, source_timezone=source_timezone or zone)
    if len(_format(datetime(2024, 11, 23, 16, 35, 42, 123456, tzinfo=dt_timezone.utc), rule)) > 160:
        raise ValueError('时间格式的显示结果超过 160 个字符。')
    return rule


def source_rows(feed):
    documents = Q(feed__isnull=True, document__kb__feed_record__feed=feed,
                  item__isnull=True, tracker__kb=feed.kb) & access.visible_q(feed.created_by, 'document__kb__')
    return TrackerRow.objects.filter(Q(feed=feed) | documents, status__in=['done', 'proposed'])


def preview_visible(feed, spec, preview):
    field = spec.get('rule', {}).get('field')
    ids = [item['row_id'] for item in preview.get('examples', [])]
    return ((not field or field in fields_for(feed)) and
            (not ids or source_rows(feed).filter(pk__in=ids).count() == len(ids)))


def source_for(job):
    from .feed_reports import source_feed
    feed = source_feed(job)
    if not isinstance(feed, KnowledgeFeed):
        raise ValueError('请从自动任务编辑记录时间。')
    access.require_feed_builder(job.user, feed)
    return feed


def scan(feed, rule, *, write=False):
    counts = {'total': 0, 'converted': 0, 'missing': 0, 'invalid': 0}
    examples = []
    rows = source_rows(feed).order_by('pk')
    last = 0
    while True:
        batch = rows.filter(pk__gt=last)
        if write:
            batch = batch.select_for_update(of=('self',))
        batch = list(batch.only('id', 'values', *TIME_FIELDS)[:250])
        if not batch:
            break
        changed = []
        for row in batch:
            counts['total'] += 1
            values = time_values(row.values, rule)
            if rule:
                raw = row.values.get(rule['field'])
                missing = raw is None or isinstance(raw, str) and not raw.strip()
                state = 'missing' if missing else 'invalid' if values['event_at'] is None else 'converted'
                counts[state] += 1
                if len(examples) < 5 and not write:
                    examples.append({'row_id': row.pk, 'raw': str(raw)[:160] if raw is not None else '', 'result': values['event_time_text'], 'state': state})
            if write and any(getattr(row, key) != value for key, value in values.items()):
                for key, value in values.items():
                    setattr(row, key, value)
                changed.append(row)
        if changed:
            TrackerRow.objects.bulk_update(changed, TIME_FIELDS, batch_size=150)
        last = batch[-1].pk
    return {**counts, 'examples': examples}


def preview(job, field, input_format, output_format, timezone_name, source_timezone, update_history):
    feed = source_for(job)
    rule = normalize(feed, field, input_format, output_format, timezone_name, source_timezone)
    if type(update_history) is not bool:
        raise ValueError('请选择仅对今后生效，或同时更新已有记录。')
    spec = {'kind': 'timestamp', 'rule': rule, 'previous_rule': feed.timestamp_rule, 'update_history': update_history}
    return spec, {'valid': True, **scan(feed, rule)}


@transaction.atomic
def approve(job, user):
    from .connector_agent import authorize
    authorize(job)
    if job.user_id != user.pk:
        raise ValueError('无法编辑此任务。')
    feed = source_for(job)
    if job.status == 'enabled':
        return feed
    if not ConnectorDraft.objects.filter(pk=job.pk, status='ready', feed__isnull=True).update(status='enabling'):
        if ConnectorDraft.objects.filter(pk=job.pk, status='enabled', feed=feed).exists():
            return feed
        raise ValueError('时间戳预览已变化，请刷新对话。')
    feed = KnowledgeFeed.objects.select_for_update().select_related('kb', 'created_by').get(pk=feed.pk)
    spec = job.spec
    if feed.timestamp_rule != spec['previous_rule']:
        raise ValueError('任务的时间戳规则已变化，请重新预览。')
    proposed = spec['rule']
    rule = normalize(feed, proposed['field'], proposed['input_format'], proposed['output_format'],
                     proposed['timezone'], proposed['source_timezone']) if proposed else {}
    feed.timestamp_rule = rule
    feed.save(update_fields=['timestamp_rule', 'updated_at'])
    result = job.preview
    if spec['update_history']:
        result = {**result, **{k: v for k, v in scan(feed, rule, write=True).items() if k != 'examples'}}
    ConnectorDraft.objects.filter(pk=job.pk).update(status='enabled', feed=feed, preview=result, updated_at=timezone.now())
    return feed
