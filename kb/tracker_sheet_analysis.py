"""Run chat analytics on the same readable fact rows as the current tracksheet."""
import json
from datetime import date, datetime, time, timezone
from functools import lru_cache
from uuid import UUID
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import connections
from django.db.models import DateTimeField, Func, Value

from .active_fields import shows_all_fields
from .feed_kb_views import _analysis_options, _analysis_zone, _in_period, _time_range, _trend_data
from .tracker_layout import _day
from .tracker_query import TrackerText
from .tracker_sheets import business_date_field


@lru_cache(maxsize=2048)
def _day_start(value, zone_name):
    day = _day(value, zone_name)
    if day is None:
        return None
    local = datetime.combine(date.fromisoformat(day), time.min, ZoneInfo(zone_name))
    return local.astimezone(timezone.utc).replace(tzinfo=None).isoformat(" ")


def with_business_date(rows, field, zone):
    if not field:
        return rows
    conn = connections[rows.db]
    conn.ensure_connection()
    conn.connection.create_function("tracker_sheet_day_start", 2, _day_start, deterministic=True)
    return rows.annotate(record_at=Func(TrackerText(field, "values"), Value(zone.key),
                                        function="tracker_sheet_day_start", output_field=DateTimeField()))


def analyze_sheet(request, sheet, service, *, full=True):
    return _analyze(request, sheet.tracker.kb, service, full=full, sheet=sheet)


def analyze_detail(request, kb, subtable, service, *, full=True):
    return _analyze(request, kb, service, full=full, subtable=subtable)


def _analyze(request, kb, service, *, full, sheet=None, subtable=""):
    """Use the same scoped rows for options, measured points, aggregates and exports."""
    from .analysis_exports import EXPORT_CHARS, EXPORT_ROWS
    from .models import KnowledgeFeed

    params = request.GET
    kind = params.get("kind", "summary")
    slug = kb.slug
    unit_field = None
    if subtable:
        rows, fields, default_day = service.detail_data(slug, subtable)
        day = params.get("date_field") or default_day
        if day and day not in fields:
            raise ValueError("请选择明细子表中可见的日期字段。")
        key = {"subtable": subtable}
        temporal = [day] if day else []
        unit_field = next((f for f in fields if f.strip().casefold() in
                           {"单位", "计量单位", "检测单位", "unit", "units"}), None)
    else:
        key = {"sheet_id": sheet.pk}
        fields = [f["label"] for f in sheet.definition["fields"]]
        rows = service.sheet_data(sheet, [sheet.tracker]).filter(status="done")
        day = business_date_field(sheet.definition)
        temporal = [f["label"] for f in sheet.definition["fields"] if f.get("type") in ("date", "time")]
    zone = _analysis_zone(settings.TIME_ZONE)
    if feed_id := params.get("feed"):
        feed = KnowledgeFeed.objects.filter(kb=kb, pk=UUID(feed_id)).first()
        if not feed:
            raise ValueError("数据源不存在。")
        zone = _analysis_zone(feed.timezone)
        if subtable:
            rows = rows.filter(row__feed=feed)
        elif sheet.definition["source"] == "documents":
            rows = rows.filter(source__document__kb__feed_record__feed=feed)
        else:
            rows = rows.filter(feed=feed)
    first, last = _time_range(request, zone)
    search, raw_filters = params.get("analysis_search", ""), params.get("analysis_filters", "[]")
    if len(raw_filters) > 30000:
        raise ValueError("分析筛选条件过长。")
    filters = json.loads(raw_filters)
    # TrackerQuery validates metadata names and operators alongside user-defined fields.
    if not isinstance(filters, list) or (not shows_all_fields(kb) and
            any(not isinstance(f, dict) or f.get("field") not in fields for f in filters)):
        raise ValueError("筛选字段无效。")
    if (params.get("object_field") in ("$source_id", "$document_name") and not shows_all_fields(kb)):
        raise ValueError("请选择有效的对象字段。")
    rows = with_business_date(rows, day, zone)
    if kind == "summary":
        op, group, measure = params.get("op", "count"), params.get("group"), params.get("measure")
        if (group and group not in fields) or (op != "count" and measure not in fields):
            raise ValueError("请选择当前追踪表中的字段。")
        metric = {"op": op, "as": "value"}
        if op != "count":
            metric["field"] = measure
        scope = _in_period(rows, first, last).order_by().values("pk") if feed_id or first or last else None
        data = service.lookup(kb_slug=slug, **key, query=search, filters=filters, _row_ids=scope,
                              group_by=[{"field": group}] if group else [], metrics=[metric],
                              limit=EXPORT_ROWS if full else 50, offset=0 if full else int(params.get("offset", 0)),
                              cap=EXPORT_CHARS if full else 250000, _export=full)
        if full and data["has_more"]:
            raise ValueError("导出最多 50,000 组，请缩小日期范围或减少分组。")
    else:
        if search or filters:
            ids = service.lookup(kb_slug=slug, **key, query=search, filters=filters, _matching_ids=True)
            rows = rows.filter(pk__in=ids)
        if kind == "options":
            response = _analysis_options(request, rows, fields, first, last, zone)
        elif kind == "trend":
            response = _trend_data(request, rows, fields, first, last, str(zone), unit_field=unit_field)
        else:
            raise ValueError("视图无效。")
        data = json.loads(response.content)
        if response.status_code != 200:
            raise ValueError(data["message"])
        if kind == "options":
            data["temporal_fields"] = temporal
        if kind == "trend":
            if subtable:
                data["notice"] = f"按「{day}」比较已完成的明细。" if day else "按主记录时间比较已完成的明细。"
            else:
                data["notice"] = "按设计表的业务日期比较已完成记录。" if day else "按设计表的记录时间比较已完成记录。"
        if sheet and sheet.definition["source"] == "documents":
            progress = service.sheet_progress(sheet)
            data.update(source_files=progress, all_files_ready=all(k == "ready" for k in progress))
            if not data["all_files_ready"]:
                data["notice"] = (data.get("notice", "") + " 部分原文件尚未整理完成。").strip()
    data.update(**key, date_field=day)
    return data
