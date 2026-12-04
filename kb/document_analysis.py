"""Aggregate the visible document catalogue, using upload dates for period comparisons."""
import json

from django.conf import settings
from django.db.models import Case, F, Q, TextField, Value, When
from django.db.models.functions import Cast, TruncDate, Upper

from .analysis_exports import EXPORT_CHARS, EXPORT_ROWS
from .analysis_sources import document_scope
from .models import Document
from .tracker_query import TrackerQuery

FILE_TYPE = "文件类型"
CHUNKS = "索引片段数"
FIELDS = {FILE_TYPE: "file_kind", "文档名": "original_name", "处理状态": "status_label",
          "入库日期": "upload_day", CHUNKS: "chunk_text"}


def _filter_documents(rows, params):
    search = params.get("analysis_search", "").strip()
    if len(search) > 300:
        raise ValueError("关键词最多 300 字。")
    if search:
        match = Q(description__icontains=search)
        for column in FIELDS.values():
            match |= Q(**{f"{column}__icontains": search})
        rows = rows.filter(match)

    raw = params.get("analysis_filters", "[]")
    if len(raw) > 30000:
        raise ValueError("分析筛选条件过长。")
    filters = json.loads(raw)
    if not isinstance(filters, list) or len(filters) > 12:
        raise ValueError("最多可使用 12 个筛选条件。")
    for rule in filters:
        if not isinstance(rule, dict) or not isinstance(rule.get("field"), str) or rule["field"] not in FIELDS:
            raise ValueError("筛选字段无效。")
        op, value = rule.get("op", "eq"), rule.get("value")
        if op not in ("eq", "contains") or not isinstance(value, str) or len(value) > 300:
            raise ValueError("请使用等于或包含来筛选文档字段。")
        lookup = "iexact" if op == "eq" else "icontains"
        rows = rows.filter(**{f"{FIELDS[rule['field']]}__{lookup}": value})
    return rows


def analyze_documents(request, kb):
    from .feed_kb_views import _analysis_options, _analysis_response, _analysis_zone, _in_period, _time_range, _trend_data

    params = request.GET
    kind = params["kind"]
    if params.get("feed") or params.get("object_field") == "$source_id":
        raise ValueError("请选择有效的文档字段。")
    zone = _analysis_zone(settings.TIME_ZONE)
    try:
        first, last = _time_range(request, zone)
    except (ValueError, OverflowError) as exc:
        raise ValueError("日期范围无效。") from exc
    rows = document_scope(kb, request.user).annotate(
        record_at=F("created_at"), record_title=F("original_name"), file_kind=Upper("file_type"),
        upload_day=Cast(TruncDate("created_at", tzinfo=zone), TextField()),
        chunk_text=Cast("chunk_count", TextField()),
        status_label=Case(*(When(status=code, then=Value(label)) for code, label in Document.Status.choices),
                          default=F("status"), output_field=TextField()),
    )
    rows = _filter_documents(rows, params)
    fields = list(FIELDS)
    op, group, measure = params.get("op", "count"), params.get("group", ""), params.get("measure", "")
    if op in ("sum", "avg", "min", "max") and measure != CHUNKS:
        raise ValueError("请选择数值字段。")
    if kind in ("options", "trend"):
        if kind == "options":
            return _analysis_options(request, rows, fields, first, last, zone, numeric_fields=[CHUNKS], columns=FIELDS)
        response = _trend_data(request, rows, fields, first, last, str(zone), columns=FIELDS, notice="按文档入库时间比较。")
        if params.get("export") and response.status_code == 200:
            return _analysis_response(request, kb, json.loads(response.content))
        return response

    if (group and group not in FIELDS) or (op != "count" and measure not in FIELDS):
        raise ValueError("请选择有效的文档字段。")
    metric = {"op": op, "as": "value"}
    if op != "count":
        metric["field"] = measure
    rows = _in_period(rows, first, last)
    full = bool(params.get("export"))
    offset = 0 if full else int(params.get("offset", "0"))
    if not 0 <= offset <= 10_000_000:
        raise ValueError("分页参数无效。")

    def expression(field, kind="text"):
        return "chunk_count" if kind == "number" else FIELDS[field]

    data = TrackerQuery.summary(expression, lambda: rows, rows.count(), [metric], [{"field": group}] if group else [],
                                EXPORT_ROWS if full else 50, offset, EXPORT_CHARS if full else 250000,
                                {"kb_slug": kb.slug, "source": "documents"}, exporting=full)
    data.update(ok=True, fields=fields, timezone=str(zone), range_from=first.isoformat() if first else None,
                range_to=last.isoformat() if last else None, notice="按文档入库时间统计。")
    return _analysis_response(request, kb, data)
