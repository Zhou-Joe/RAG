"""Ordering of source-table cells before pagination."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import InvalidOperation
from functools import lru_cache
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connections
from django.db.models import Case, F, FloatField, Func, TextField, Value, When
from django.db.models.functions import Cast, Lower, NullIf

from .feed_timestamps import _parse
from .tracker_query import NUMERIC, TrackerText


@lru_cache(maxsize=2048)
def _timestamp(raw, zone):
    if raw in (None, ""):
        return None
    try:
        return _parse(raw, {"input_format": "auto", "source_timezone": zone}).timestamp()
    except (ValueError, TypeError, OverflowError, OSError, InvalidOperation):
        return None


def timestamp(raw):
    return _timestamp(raw, settings.TIME_ZONE) if isinstance(raw, (str, int, float)) else None


def cell_time(qs, field):
    connection = connections[qs.db]
    connection.ensure_connection()
    connection.connection.create_function("engenie_cell_time", 1, timestamp, deterministic=True)
    expression = Func(TrackerText(field, "values"), function="engenie_cell_time", output_field=FloatField())
    from .models import TrackerRow
    if qs.model is TrackerRow:
        # Existing feed rules may use custom input formats and source time zones.
        # Django stores aware datetimes as UTC in the project's SQLite backend.
        def epoch(value):
            if value is None:
                return None
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp()
        connection.connection.create_function("engenie_stored_time", 1, epoch, deterministic=True)
        return Case(When(event_time_rule__field=field, event_time_text__isnull=False,
                         then=Func(F("event_at"), function="engenie_stored_time", output_field=FloatField())),
                    default=expression, output_field=FloatField())
    return expression


def days_between(first, last):
    zone = ZoneInfo(settings.TIME_ZONE)
    try:
        start = datetime.combine(date.fromisoformat(first), time.min, zone) if first else None
        end = datetime.combine(date.fromisoformat(last) + timedelta(days=1), time.min, zone) if last else None
    except (ValueError, OverflowError):
        raise ValueError("请选择有效的日期范围。") from None
    if start and end and end <= start:
        raise ValueError("结束日期不能早于开始日期。")
    return start, end


def order_cell(qs, key, descending, kind="", *, tie="pk"):
    def ordered(name):
        expr = F(name)
        return expr.desc(nulls_last=True) if descending else expr.asc(nulls_last=True)
    if kind == "date":
        return qs.alias(cell_stamp=cell_time(qs, key)).order_by(ordered("cell_stamp"), tie)
    qs = qs.alias(cell_text=NullIf(TrackerText(key, "values"), Value(""), output_field=TextField()))
    if kind == "text" or kind == "time":
        return qs.alias(cell_label=Lower("cell_text")).order_by(ordered("cell_label"), tie)
    return order_scalar(qs, "cell_text", descending, tie)


def order_scalar(qs, alias, descending, tie):
    numeric = Case(When(**{alias + "__regex": NUMERIC}, then=Cast(alias, FloatField())),
                   default=Value(None), output_field=FloatField())
    qs = qs.alias(cell_number=numeric, cell_label=Lower(alias))
    ordered = lambda field: F(field).desc(nulls_last=True) if descending else F(field).asc(nulls_last=True)
    return qs.order_by(ordered("cell_number"), ordered("cell_label"), tie)
