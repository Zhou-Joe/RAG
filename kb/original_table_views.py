"""Authorized, paginated original tables for the analysis page."""
from hashlib import blake2s
import re
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import F, Value
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access
from .active_fields import visible_fields
from .analysis_sources import analysis_sources, document_scope
from .feed_kb_views import _analysis_library
from .feed_timestamps import mapped_time, record_time
from .models import Document, KnowledgeBase, TableViewPreference, TrackerRow
from .original_documents import selected_table, table_menu
from .table_order import cell_time, days_between, order_cell, timestamp
from .tracker_query import NUMERIC, TrackerQuery
from .tracker_sheets import business_date_field


def _response(fields, **data):
    return JsonResponse({"ok": True, "fields": fields, **data})


def _paged(items, number):
    page = Paginator(items, 40).get_page(number)
    return page, {"page": page.number, "pages": page.paginator.num_pages, "total": page.paginator.count}


def _document(docs, key):
    try:
        doc_id = UUID(key)
    except (ValueError, TypeError, AttributeError):
        raise Http404 from None
    return get_object_or_404(docs.only("pk", "kb_id", "original_name", "file_type", "created_at", "updated_at"), pk=doc_id)


def _doc_menu(docs, params):
    search = params.get("q", "").strip()[:200]
    if search:
        docs = docs.filter(original_name__icontains=search)
    page, meta = _paged(docs.order_by("-created_at", "pk").values("pk", "original_name"), params.get("page"))
    return _response([], documents=[{"id": str(d["pk"]), "name": d["original_name"]} for d in page], **meta)


def _sorted_rows(rows, index, desc, time_index, start, end, default_at, sort_time):
    def stamp(row):
        return timestamp(row[time_index]) if time_index is not None and time_index < len(row) else (
            default_at.timestamp() if time_index is None else None)
    if start or end:
        lo, hi = start.timestamp() if start else None, end.timestamp() if end else None
        rows = [row for row in rows if (ts := stamp(row)) is not None and
                (lo is None or ts >= lo) and (hi is None or ts < hi)]
    if index is None and not sort_time:
        return rows
    numeric, texts, missing = [], [], []
    for row in rows:
        value = stamp(row) if sort_time else (row[index] if index < len(row) else None)
        if value in (None, ""):
            missing.append(row)
        elif (sort_time or re.fullmatch(NUMERIC, str(value))):
            numeric.append((float(value), row))
        else:
            texts.append((str(value).casefold(), row))
    return [r for _, r in sorted(numeric, key=lambda x:x[0], reverse=desc)] + [
        r for _, r in sorted(texts, key=lambda x:x[0], reverse=desc)] + missing


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def original(request, slug):
    from .views import _editable_tracker_rows
    kb = _analysis_library(request, slug)
    params = request.POST if request.method == "POST" else request.GET
    kind = params.get("kind", "rows")
    if kind not in ({"timestamp"} if request.method == "POST" else {"documents", "tables", "rows"}):
        return JsonResponse({"ok": False, "message": "请求无效。"}, status=400)
    source, _ = analysis_sources(kb, request.user, params.get("source", ""))
    if not source:
        raise Http404
    qs = doc = None
    types = {}
    default_day = ""
    try:
        if not source.tracker:
            docs = document_scope(kb, request.user).filter(status=Document.Status.COMPLETED)
            if kind == "documents":
                return _doc_menu(docs, params)
            doc = _document(docs, params.get("document"))
            if kind == "tables":
                return _response([], tables=table_menu(doc))
            selected_key = params.get("table")
            table = selected_table(doc, selected_key)
            if table is None:
                raise Http404
            fields = table.fields
            pref_key = f"document:{doc.pk}:{selected_key}"
            if table.worksheet is not None:
                qs = TrackerRow.objects.filter(document=doc, source_sheet=table.worksheet, source_row__isnull=False,
                                               status="done").annotate(record_at=Value(doc.created_at)).order_by("source_row", "pk")
        elif kind in ("documents", "tables"):
            raise Http404
        elif source.subtable:
            query = TrackerQuery(lambda lib: access.kb_accessible(request.user, lib),
                                 source_libraries=KnowledgeBase.objects.filter(access.kb_q(request.user)))
            label = source.subtable["label"]
            qs, fields, default_day = query.detail_data(source.kb.slug, label)
            qs = qs.order_by("-record_at", "pk")
            types = {f["label"]: f.get("type", "") for f in source.subtable["fields"]}
            pref_key = f"subtable:{source.tracker.pk}:{blake2s(label.encode(), digest_size=12).hexdigest()}"
        elif source.sheet:
            sheet = source.sheet
            types = {f["label"]: f.get("type", "text") for f in sheet.definition["fields"]}
            fields = list(types)
            default_day = business_date_field(sheet.definition) or ""
            query = TrackerQuery(lambda lib: access.kb_accessible(request.user, lib),
                                 source_libraries=KnowledgeBase.objects.filter(access.kb_q(request.user)))
            qs = query.sheet_data(sheet, [source.tracker]).filter(status="done").order_by("record_title", "pk")
            pref_key = f"sheet:{sheet.pk}"
        else:
            fields = visible_fields(source.kb, source.tracker)
            types = {f["label"]: f.get("type", "") for f in source.tracker.fields if isinstance(f, dict) and f.get("label") in fields}
            qs = _editable_tracker_rows(source.tracker, source.kb, request.user).filter(status="done").annotate(
                record_at=record_time(mapped_time(fields))).order_by(F("record_at").desc(nulls_last=True), "pk")
            pref_key = f"tracker:{source.tracker.pk}"
        preference_scope = dict(user=request.user, kb_id=doc.kb_id if doc else source.kb.pk, source_key=pref_key)
        prefs = TableViewPreference.objects.filter(**preference_scope)
        if request.method == "POST":
            field = params.get("timestamp_field", "")
            if field and field not in fields:
                raise ValueError("请选择可见的时间戳列。")
            if field:
                TableViewPreference.objects.update_or_create(**preference_scope, defaults={"timestamp_field": field})
            else:
                prefs.delete()
            return _response([], timestamp_field=field)
        saved = prefs.values_list("timestamp_field", flat=True).first()
        saved = saved if saved in fields else ""
        effective = saved or default_day
        choosing = params.get("sort", "time" if effective else "")
        if choosing not in ("", "time") and not (choosing.isascii() and choosing.isdigit() and len(choosing) <= 6 and int(choosing) < len(fields)):
            raise ValueError("请选择有效的排序字段。")
        column = int(choosing) if choosing not in ("", "time") else None
        sort_time = choosing == "time" or (column is not None and fields[column] == effective)
        descending = params.get("desc", "1" if choosing == "time" else "0") == "1"
        start, end = days_between(params.get("from"), params.get("to"))
        if qs is not None:
            if start or end or sort_time:
                qs = qs.alias(table_stamp=cell_time(qs, effective) if effective else F("record_at"))
                if start:
                    qs = qs.filter(table_stamp__gte=start.timestamp() if effective else start)
                if end:
                    qs = qs.filter(table_stamp__lt=end.timestamp() if effective else end)
            if sort_time:
                expr = F("table_stamp")
                qs = qs.order_by(expr.desc(nulls_last=True) if descending else expr.asc(nulls_last=True), "pk")
            elif column is not None:
                qs = order_cell(qs, fields[column], descending, types.get(fields[column], ""))
            page, meta = _paged(qs.values_list("values", flat=True), params.get("page"))
            cells = [[vals.get(f) for f in fields] for vals in page]
        else:
            rows = _sorted_rows(table.rows, column, descending, fields.index(effective) if effective else None,
                                start, end, doc.created_at, sort_time)
            page, meta = _paged(rows, params.get("page"))
            cells = [row + [None] * (len(fields)-len(row)) for row in page]
        return _response(fields, rows=cells, sort=choosing, desc=descending, timestamp_field=saved,
                         default_field=default_day, **meta)
    except (ValueError, OverflowError) as exc:
        return JsonResponse({"ok": False, "message": str(exc)[:300]}, status=400)
