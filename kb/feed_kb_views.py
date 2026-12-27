"""Read-only browsing and aggregation for an automatically collected knowledge base."""

from __future__ import annotations

from datetime import date, datetime, timedelta, time

from .feed_timestamps import mapped_time, record_time, time_range
import bisect
import json
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Case, Count, F, FloatField, Max, Min, Q, Sum, TextField, Value, When
from django.db.models.functions import (
    Cast, Length, Trim, TruncDay, TruncHour, TruncMinute, TruncMonth, TruncWeek, TruncYear)
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from .tracker_items import item_name_expression, project_items, visible_uploads
from . import access
from .active_fields import extraction_fields, shows_all_fields, visible_fields
from .tracker_subtables import column_names, detail_parents, display_detail, inherited_fields, specs
from .models import Document, FeedRun, KbTracker, KnowledgeBase, KnowledgeFeed, TrackerDetail, TrackerRow
from .tracker_query import NUMERIC, TrackerQuery, TrackerText, cell


def _analysis_library(request, slug):
    kb = get_object_or_404(KnowledgeBase.objects.select_related("parent"), slug=slug)
    if not access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    return kb


@login_required
@require_GET
def analysis_page(request, slug):
    from .analysis_sources import analysis_sources
    from .document_analysis import FIELDS, FILE_TYPE

    kb = _analysis_library(request, slug)
    source, sources = analysis_sources(kb, request.user, request.GET.get("source", ""), menu=True)
    library = source.kb if source else kb
    tracker, sheet = (source.tracker, source.sheet) if source else (None, None)
    documents = bool(source and tracker is None)
    engine = library.engine_mode if tracker else None
    fields = ([f["label"] for f in sheet.definition["fields"]] if sheet else
              list(FIELDS) if documents else inherited_fields(tracker) if tracker else [])
    object_fields = (sheet.definition["view"].get("rows") or fields) if sheet else ()
    detail = source.subtable if source else None
    if detail:
        try:
            _, fields, _ = _analysis_service(request.user).detail_data(library.slug, detail["label"])
        except ValueError as exc:
            raise Http404 from exc
        # Prefer the category column over numeric readings and inherited identifiers.
        object_fields = [f["label"] for f in detail["fields"] if f.get("type", "text") == "text"] or fields
    template = "kb/_analysis_panel.html" if request.GET.get("_fragment") == "analysis" else "kb/analysis.html"
    return render(request, template, {
        "kb": kb, "source": source, "sources": sources, "tracker": tracker, "current_sheet": sheet,
        "has_data": source is not None, "document_mode": documents, "tracker_fields": fields,
        "feeds": library.feeds.order_by("created_at") if engine == "records" else (),
        "record_feed": engine == "records", "active_fields_all": bool(tracker and shows_all_fields(library)),
        "default_object_field": FILE_TYPE if documents else next(iter(object_fields), ""),
        "default_group": FILE_TYPE if documents else object_fields[0] if detail and object_fields else "",
        "show_parameters": bool(tracker and not detail and (not engine or request.GET.get("item")) and
                                tracker.rows.filter(feed__kb=library, status="done").exists()),
    })


def _analysis_service(user):
    return TrackerQuery(lambda lib: access.kb_accessible(user, lib),
                        source_libraries=KnowledgeBase.objects.filter(access.kb_q(user)))


@login_required
@require_GET
def analysis_data(request, slug):
    from .analysis_sources import analysis_sources

    kb = _analysis_library(request, slug)
    kind, export = request.GET.get("kind"), request.GET.get("export", "")
    if kind not in ("options", "summary", "trend") or (export and (kind == "options" or export not in ("xlsx", "svg"))):
        return JsonResponse({"ok": False, "message": "视图或导出格式无效。"}, status=400)
    source, _ = analysis_sources(kb, request.user, request.GET.get("source", ""))
    if source is None or source.tracker is None:
        if not shows_all_fields(kb):
            raise Http404
        from .document_analysis import analyze_documents
        try:
            return analyze_documents(request, kb)
        except (TypeError, ValueError, OverflowError) as exc:
            return JsonResponse({"ok": False, "message": str(exc)[:400]}, status=400)
    library, sheet = source.kb, source.sheet
    if request.GET.get("object_field") in ("$source_id", "$document_name") and not shows_all_fields(library):
        return JsonResponse({"ok": False, "message": "请选择有效的对象字段。"}, status=400)
    if not sheet and not source.subtable:
        if library.engine_mode == "records":
            return feed_data(request, library.slug, analysis=True)
        if request.GET.get("feed"):
            return JsonResponse({"ok": False, "message": "文档追踪表请按知识库分析。"}, status=400)
        return tracker_data(request, library.slug, include_feed_rows=True)
    from .tracker_sheet_analysis import analyze_detail, analyze_sheet
    service = _analysis_service(request.user)
    try:
        if source.subtable:
            data = analyze_detail(request, library, source.subtable["label"], service, full=bool(export))
        else:
            data = analyze_sheet(request, sheet, service, full=bool(export))
    except (TypeError, ValueError, OverflowError) as exc:
        return JsonResponse({"ok": False, "message": str(exc)[:400]}, status=400)
    return _analysis_response(request, library, {"ok": True, **data})


def _run_info(run, *, show_error=False):
    if run is None:
        return None
    return {
        "id": str(run.pk),
        "feed_id": str(run.feed_id),
        "feed_name": run.feed.kb.name,
        "status": run.status,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "counts": run.counts if isinstance(run.counts, dict) else {},
        "error": run.error if show_error else "",
    }


@user_passes_test(access.can_use_kbs)
@login_required
@require_GET
def feed_data(request, slug, *, analysis=False):
    kb = get_object_or_404(KnowledgeBase, slug=slug, category="business")
    if not access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    feeds = KnowledgeFeed.objects.filter(kb=kb)
    if not feeds.exists():
        raise Http404("采集任务不存在")

    feed_id = request.GET.get("feed", "")
    if feed_id:
        try:
            feed_id = UUID(feed_id)
        except (TypeError, ValueError, AttributeError):
            return JsonResponse({"ok": False, "message": "数据源无效。"}, status=400)
        feeds = feeds.filter(pk=feed_id)
        if not feeds.exists():
            raise Http404("数据源不存在")

    runs = FeedRun.objects.filter(feed__in=feeds).select_related("feed__kb")
    latest_run = runs.order_by("-started_at", "-pk").first()
    latest_success = runs.filter(status="completed").order_by("-finished_at", "-pk").first()
    analysis = analysis or request.GET.get("kind") == "projection"
    scope = request.GET.get("scope", "history" if analysis else "latest")
    batch = request.GET.get("batch") if analysis and scope == "latest" else None
    if batch:
        try:
            snapshot = runs.filter(pk=UUID(batch), status="completed").first()
        except ValueError:
            snapshot = None
        if snapshot is None:
            return JsonResponse({"ok": False, "message": "所选批次不可用，请返回追踪表刷新。"}, status=400)
        current_run = latest_success
        latest_success = snapshot
    latest_mode = None
    if latest_success:
        latest_mode = latest_success.counts.get("write_mode") if isinstance(latest_success.counts, dict) else None
        if latest_mode not in ("append", "upsert"):
            latest_mode = ("append" if TrackerRow.objects.filter(feed_run=latest_success).exists()
                           else latest_success.feed.write_mode)
    if batch and latest_mode == "upsert" and current_run.pk != latest_success.pk:
        return JsonResponse({"ok": False, "message": "该批次已被更新，请返回追踪表刷新。"}, status=400)
    if scope not in ("latest", "history"):
        return JsonResponse({"ok": False, "message": "查看范围无效。"}, status=400)
    if scope == "history":
        row_scope = Q(feed__in=feeds)
    elif latest_success is None:
        row_scope = Q(pk__in=[])
    elif latest_mode == "upsert":
        # Upsert replaces the current row instead of creating a batch snapshot.
        row_scope = Q(feed_id=latest_success.feed_id, feed_run__isnull=True)
    else:
        row_scope = Q(feed_run_id=latest_success.pk)

    tracker = KbTracker.objects.filter(kb=kb).first()
    common = {
        "scope": scope,
        "latest_run": _run_info(latest_run, show_error=access.can_manage_kb(request.user, kb)),
        "latest_success": _run_info(latest_success),
        "latest_is_current": latest_mode == "upsert",
    }
    trend_timezone = feeds.first().timezone if feed_id else settings.TIME_ZONE
    # Options, aggregates, charts and exports must see the same batch.
    records = row_scope if analysis else Q(feed__in=feeds)
    kind = request.GET.get("kind", "rows")
    if (not analysis and tracker and tracker.enabled and
            (kind == "progress" or kind == "rows" and "status" in request.GET)
            and access.can_manage_kb(request.user, kb)):
        from .feed_extraction import with_progress
        from .tracker_items import status_filters, status_summary
        rows = with_progress(tracker.rows.filter(row_scope, status="done"))
        counts, revision = status_summary(rows, state="extraction_state", stamp="extraction_stamp")
        if kind == "progress":
            return JsonResponse({"status_counts": counts, "status_revision": revision},
                                headers={"Cache-Control": "private, no-store"})
        selected = request.GET["status"]
        if selected not in status_filters:
            return JsonResponse({"ok": False, "message": "记录状态无效"}, status=400)
        common.update(status_counts=counts, status_revision=revision, feed_progress=True)
        if selected != "all":
            row_scope &= Q(pk__in=rows.filter(extraction_state__in=status_filters[selected]).values("pk"))
    return _record_data(request, kb, tracker, row_scope, records, common,
                        trend_timezone=trend_timezone)


@user_passes_test(access.can_use_kbs)
@login_required
@require_GET
def tracker_data(request, slug, *, include_feed_rows=False):
    """Browse visible tracker rows. Clients can opt into status filters and progress updates."""
    from .views import _scope_docs

    kb = get_object_or_404(KnowledgeBase, slug=slug)
    if not access.kb_accessible(request.user, kb):
        raise Http404("知识库不存在")
    tracker = KbTracker.objects.filter(kb=kb).first()
    if not (tracker and (tracker.enabled or access.can_manage_kb(request.user, kb)) and tracker.has_fields_or_items):
        raise Http404("追踪表不存在")
    docs = _scope_docs(kb, request.user)
    if getattr(getattr(kb, "archive_policy", None), "registry", False):
        scope = Q(tracker=tracker, item_id__in=project_items(docs))
    else:
        scope = Q(tracker=tracker, feed__isnull=True) & (Q(document__in=docs) | visible_uploads(docs))
    if include_feed_rows:
        scope |= Q(tracker=tracker, feed__kb=kb, document__isnull=True, item__isnull=True)
        scope |= Q(tracker=tracker, feed__isnull=True, document__isnull=True, item__isnull=True,
                   external_id__startswith="digest:")
    # Append-mode document feeds retain completed old versions as superseded
    # documents. Only the trend needs their past snapshots; the record list
    # and ordinary aggregation continue to show current documents.
    historical = (
        Q(tracker=tracker, feed__isnull=True, document__status=Document.Status.SUPERSEDED,
          document__kb__parent=kb, document__kb__feed_record__feed__kb=kb,
          document__kb__feed_record__deleted=False, document__kb__feed_record__paused=False,
          document__kb__feed_record__feed__write_mode="append",
          document__kb__feed_record__feed__adapter_spec__ingest_mode="documents")
        & access.visible_q(request.user, "document__kb__")
    )
    common = {"scope": "history"}
    if not kb.table_query and request.GET.get("kind") == "progress":
        from .tracker_items import status_summary
        counts, revision = status_summary(TrackerRow.objects.filter(scope))
        return JsonResponse({"status_counts": counts, "status_revision": revision},
                            headers={"Cache-Control": "private, no-store"})
    if not kb.table_query and request.GET.get("kind", "rows") in ("rows", "record") and "status" in request.GET:
        from .tracker_items import status_summary, status_filters
        status = request.GET["status"]
        if status not in status_filters:
            return JsonResponse({"ok": False, "message": "记录状态无效"}, status=400)
        common["record_status"] = status
        if request.GET.get("kind", "rows") == "rows":
            common["status_counts"], common["status_revision"] = status_summary(TrackerRow.objects.filter(scope))
    return _record_data(request, kb, tracker, scope, scope, common,
                        trend_scope=scope | historical, include_records_without_fields=not tracker.fields)


def _analysis_zone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return ZoneInfo(settings.TIME_ZONE)


def _time_range(request, zone):
    """Local datetimes are [from, to); legacy calendar end dates include the day."""
    def boundary(name, end=False):
        raw = request.GET.get(name, "").strip()
        if not raw:
            return None
        if len(raw) > 64:
            raise ValueError
        if len(raw) == 10:
            value = date.fromisoformat(raw)
            if end:
                value += timedelta(days=1)
            return datetime.combine(value, time.min, tzinfo=zone)
        value = datetime.fromisoformat(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=zone)
        return value.astimezone(zone)

    first, last = boundary("from"), boundary("to", end=True)
    if first is not None and last is not None and first >= last:
        raise ValueError
    return first, last


def _numeric_fields(rows, fields):
    """Classify complete scoped data with the same scalar parsing used by metrics."""
    annotations = {}
    metrics = {}
    for index, field in enumerate(fields):
        raw, number = f"option_raw_{index}", f"option_number_{index}"
        annotations[raw] = Cast(TrackerText(field, "values"), TextField())
        annotations[number] = Case(
            When(**{raw + "__regex": NUMERIC}, then=Cast(F(raw), FloatField())),
            default=Value(None), output_field=FloatField())
        # Numeric strings such as 1e999 match the grammar but are not usable
        # finite values. Do not advertise a field containing only those values.
        metrics[f"field_{index}"] = Count(number, filter=Q(**{
            number + "__gte": -float.fromhex('0x1.fffffffffffffp+1023'),
            number + "__lte": float.fromhex('0x1.fffffffffffffp+1023'),
        }))
    if not fields:
        return []
    counts = rows.order_by().annotate(**annotations).aggregate(**metrics)
    return [field for index, field in enumerate(fields) if counts[f"field_{index}"]]


def _in_period(rows, first, last, mapped=None):
    if mapped is not None:
        return rows.filter(time_range(mapped, first=first, last=last))
    if first is not None:
        rows = rows.filter(record_at__gte=first)
    if last is not None:
        rows = rows.filter(record_at__lt=last)
    return rows


def _analysis_value(field, columns):
    """The document catalogue uses typed SQL columns; tracksheets store their fields in JSON."""
    return F(columns[field]) if columns is not None else TrackerText(field, "values")


def _analysis_options(request, rows, fields, first, last, zone, *, mapped=None, numeric_fields=None, columns=None):
    object_field = request.GET.get("object_field", "")
    query = request.GET.get("object_query", "").strip()
    try:
        offset = int(request.GET.get("object_offset", "0"))
        if offset < 0 or offset > 100_000 or len(query) > 200:
            raise ValueError
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "message": "对象搜索或分页参数无效。"}, status=400)
    if object_field and object_field not in fields and object_field not in ("$source_id", "$document_name"):
        return JsonResponse({"ok": False, "message": "请选择有效的对象字段。"}, status=400)
    bounds = rows.aggregate(data_from=Min('record_at'), data_to=Max('record_at'))
    rows = _in_period(rows, first, last, mapped)
    if numeric_fields is None:
        numeric_fields = _numeric_fields(rows, fields)
    values = []
    if object_field:
        expression = (Cast(F("external_id"), TextField()) if object_field == "$source_id" else
                      F("record_title") if object_field == "$document_name" else
                      Cast(_analysis_value(object_field, columns), TextField()))
        choices = rows.order_by().annotate(option_value=expression).annotate(
            option_length=Length("option_value"),
        ).filter(option_length__lte=200, option_value__regex=r'\S')
        if query:
            choices = choices.filter(option_value__icontains=query)
        values = list(choices.values_list("option_value", flat=True).distinct().order_by("option_value")
                      [offset:offset + 51])
    has_more = len(values) > 50
    response = JsonResponse({
        "ok": True, "kind": "options", "fields": fields, "numeric_fields": numeric_fields,
        "object_field": object_field, "object_values": values[:50],
        "object_has_more": has_more, "object_next_offset": offset + 50 if has_more else None,
        "series_max": _TREND_SERIES_MAX, "timezone": str(zone),
        "range_from": first.isoformat() if first else None,
        "range_to": last.isoformat() if last else None,
        "data_from": bounds["data_from"].astimezone(zone).isoformat() if bounds["data_from"] else None,
        "data_to": bounds["data_to"].astimezone(zone).isoformat() if bounds["data_to"] else None,
    })
    response["Cache-Control"] = "private, no-store"
    return response


def _record_data(request, kb, tracker, row_scope, record_scope, common, *, trend_timezone=None,
                 trend_scope=None, include_records_without_fields=False):
    """Shared read-only paging and aggregation for feed and manual tracksheets."""
    slug = kb.slug
    zone = _analysis_zone(trend_timezone or settings.TIME_ZONE)
    try:
        first, last = _time_range(request, zone)
    except (TypeError, ValueError, OverflowError):
        return JsonResponse({"ok": False, "message": "日期范围无效。"}, status=400)
    # A repeating field is a separate table. Only scalar columns participate
    # in the parent's paging, filters, dates and aggregates.
    fields = inherited_fields(tracker)
    time_scope = time_range(mapped_time(fields), first=first, last=last)
    row_scope &= time_scope
    analysis_base_scope = trend_scope if trend_scope is not None else record_scope

    kind = request.GET.get("kind", "rows")
    details = {}
    if kind in ("rows", "record") and tracker:
        visible = set(visible_fields(kb, tracker))
        details = {f["label"]: f for f in specs(tracker.fields) if f["label"] in visible}
        if kind == "rows" and "status" in request.GET and access.can_manage_kb(request.user, kb):
            common["detail_columns"] = {key: column_names(field) for key, field in details.items()}
    if kind == "matrix":
        from .tracker_layout import matrix
        return matrix(request, TrackerRow.objects.filter(analysis_base_scope, tracker=tracker), fields, zone)
    export_format = request.GET.get("export", "")
    full = bool(export_format or getattr(request, "analysis_full_result", False))
    if export_format and (export_format not in ("xlsx", "svg") or kind not in ("summary", "trend")):
        return JsonResponse({"ok": False, "message": "仅汇总与周期对比支持导出，格式为 xlsx/svg。"}, status=400)
    if kind not in ("rows", "summary", "record", "trend", "options", "projection"):
        return JsonResponse({"ok": False, "message": "视图无效。"}, status=400)
    if kind == "projection":
        analysis_base_scope = row_scope
    if kind in ("summary", "trend", "options", "projection"):
        try:
            raw_filters = request.GET.get("analysis_filters", "[]")
            if len(raw_filters) > 30000:
                raise ValueError("分析筛选条件过长。")
            filters = json.loads(raw_filters)
            if not isinstance(filters, list):
                raise ValueError("分析筛选条件必须为列表。")
            if any(isinstance(item, dict) and item.get('field') not in fields for item in filters):
                raise ValueError('筛选字段无效。')
            search = request.GET.get("analysis_search", "")
            if search or filters:
                ids = TrackerQuery(lambda library: library.pk == kb.pk, row_scope=analysis_base_scope).lookup(
                    kb_slug=slug, query=search, filters=filters, _matching_ids=True)
                analysis_base_scope &= Q(pk__in=ids)
                row_scope &= Q(pk__in=ids)
        except (TypeError, ValueError, OverflowError) as exc:
            return JsonResponse({"ok": False, "message": str(exc)[:400]}, status=400)
    analysis_scope = analysis_base_scope & time_scope
    if kind == "projection":
        from .tracker_sheet_grid import project_records
        try:
            return JsonResponse(project_records(TrackerRow.objects.filter(analysis_scope, tracker=tracker), fields, request.GET))
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
    if kind in ("options", "trend"):
        mapped = mapped_time(fields)
        rows = TrackerRow.objects.filter(analysis_base_scope, tracker=tracker, status="done").annotate(
            record_at=record_time(mapped), record_title=item_name_expression())
        if kind == "options":
            return _analysis_options(request, rows, fields, first, last, zone, mapped=mapped)
        response = _trend_data(request, rows, fields, first, last, str(zone), mapped=mapped)
        if export_format and response.status_code == 200:
            return _analysis_response(request, kb, json.loads(response.content))
        return response
    if kind == "record":
        try:
            row_id = int(request.GET.get("row", ""))
            if row_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return JsonResponse({"ok": False, "message": "记录编号无效。"}, status=400)
        from .tracker_items import status_filters
        row = get_object_or_404(TrackerRow.objects.filter(record_scope), pk=row_id, tracker=tracker,
                                status__in=status_filters[common.get("record_status", "done")])
        if details and (row.document_id or row.item_id) and not detail_parents(tracker, tracker.rows.filter(pk=row.pk)).exists():
            details = {}
        if "detail" in request.GET:
            label = request.GET["detail"]
            if label not in details:
                return JsonResponse({"ok": False, "message": "明细子表不可用。"}, status=400)
            detail = display_detail(row.values.get(label), details[label])
            return JsonResponse({"ok": True, "row_id": row.pk, "detail": detail},
                                headers={"Cache-Control": "private, no-store"})
        # The expanded row and review editor also need the repeating fields.
        if details:
            fields = visible_fields(kb, tracker)
        from django.urls import reverse
        from .tracker_evidence import field_links
        members = {}
        if row.item_id:
            docs = (Document.objects.filter(archive_record__projects=row.item.project_id)
                    if row.item.project_id else row.item.documents)
            members = {str(d.pk): d for d in docs.only("pk", "original_name").order_by("created_at", "pk")}
        sources = [{"name": d.original_name, "url": reverse("kb:document_html", args=[d.pk])} for d in members.values()]
        if row.report_source:
            from .pdf_reports import source_link
            sources.append(source_link(row.document_id, row.report_source))
        if not row.item_id and row.document_id and (row.field_sources or row.proposed_sources):
            members = {str(row.document_id): row.document}
        field_sources = field_links(row.field_sources, members, fields)
        review = None
        if row.status == TrackerRow.Status.PROPOSED and access.can_manage_kb(request.user, kb):
            review = {"row": row.pk, "doc": row.record_name, "fields": fields,
                      "old": [row.values.get(key, "") for key in fields],
                      "new": [row.proposed_values.get(key, "") for key in fields], "updated_at": row.updated_at.isoformat(),
                      "old_sources": field_sources,
                      "new_sources": field_links(row.proposed_sources, members, fields)}
        # Only the editor needs the unabridged JSON. Readers open formatted details by name.
        editable_details = details and row.status == TrackerRow.Status.DONE and access.can_manage_kb(request.user, kb)
        values = {key: cell(row.values[key], 2000) for key in fields if key in row.values and key not in details}
        values.update({key: row.values.get(key) if editable_details else None for key in details})
        response = JsonResponse({"ok": True, "row_id": row.pk, "source_id": row.external_id, "review": review,
                                 "sources": sources, "field_sources": field_sources,
                                 "source_sheet": row.source_sheet, "source_row": row.source_row,
                                 "values": values})
        response["Cache-Control"] = "private, no-store"
        return response
    try:
        offset = int(request.GET.get("offset", "0"))
        column_offset = int(request.GET.get("column_offset", "0"))
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "message": "分页参数无效。"}, status=400)
    if column_offset < 0 or column_offset >= max(1, len(fields)) or column_offset % 12:
        return JsonResponse({"ok": False, "message": "字段页码无效。"}, status=400)
    common = {**common,
        "ok": True,
        "fields": fields,
        "extraction_fields": extraction_fields(kb, tracker),
        "active_fields_all": shows_all_fields(kb),
        "column_offset": column_offset,
        "timezone": str(zone),
        "range_from": first.isoformat() if first else None,
        "range_to": last.isoformat() if last else None,
    }
    if not fields and not (include_records_without_fields or details):
        common.update({"kind": "tracker_summary" if kind == "summary" else kind,
                       "total_matched": 0, "total_groups": 0, "rows": [], "groups": [], "has_more": False})
        return _analysis_response(request, kb, common)

    record_status = common.get("record_status", "done")
    if record_status == "processing":
        row_scope &= Q(status__in=[TrackerRow.Status.RUNNING, TrackerRow.Status.PENDING])
        record_status = "all"
    query = TrackerQuery(lambda library: library.pk == kb.pk,
                         row_scope=analysis_scope if kind == "summary" and request.GET.get("scope") == "history"
                         else row_scope)
    search = request.GET.get("q", "").strip()
    field = request.GET.get("field", "")
    value = request.GET.get("value", "").strip()
    filters = [{"field": field, "op": "contains", "value": value}] if field and value else []
    try:
        if field and field not in fields:
            raise ValueError("筛选字段无效。")
        if kind == "rows":
            result = query.lookup(kb_slug=slug, query=search, filters=filters,
                                  columns=fields[column_offset:column_offset + 12], limit=25, offset=offset,
                                  cell_chars=2000, cap=250000, status=record_status,
                                  _view_order=(request.GET["sort"], request.GET.get("desc") == "1") if request.GET.get("sort") else None)
            if common.get("feed_progress"):
                from .models import FeedRowExtraction
                jobs = FeedRowExtraction.objects.in_bulk([r["row_id"] for r in result["rows"]])
                for record in result["rows"]:
                    if job := jobs.get(record["row_id"]):
                        record.update(status=job.status, error=job.error)
            if details:
                # Counts for the visible page only, without transferring large JSON cells.
                result["subtables"] = list(details)
                counts = {row["row_id"]: {} for row in result["rows"]}
                parents = detail_parents(tracker, tracker.rows.filter(pk__in=counts))
                for item in TrackerDetail.objects.filter(row_id__in=parents, label__in=details).values(
                        "row_id", "label").annotate(total=Count("pk")):
                    counts[item["row_id"]][item["label"]] = item["total"]
                for row in result["rows"]:
                    row["detail_counts"] = counts[row["row_id"]]
        else:
            group = request.GET.get("group", "")
            operation = request.GET.get("op", "count")
            measure = request.GET.get("measure", "")
            if group and group not in fields:
                raise ValueError("分组字段无效。")
            if operation not in ("count", "distinct_count", "sum", "avg", "min", "max"):
                raise ValueError("统计方式无效。")
            if operation != "count" and measure not in fields:
                raise ValueError("请选择统计字段。")
            metrics = [{"op": operation, "as": "value"} if operation == "count"
                       else {"op": operation, "field": measure, "as": "value"}]
            result = query.lookup(kb_slug=slug, query=search, filters=filters,
                                  metrics=metrics, group_by=[{"field": group}] if group else [],
                                  limit=50000 if full else 50, offset=0 if full else offset,
                                  cap=20_000_000 if full else 250000, _export=full)
            if full and result.get("has_more"):
                raise ValueError("导出最多 50,000 组，请缩小日期范围或减少分组。")
    except (TypeError, ValueError, OverflowError) as exc:
        return JsonResponse({"ok": False, "message": str(exc)[:400]}, status=400)

    return _analysis_response(request, kb, {**common, **result})


def _analysis_response(request, kb, data):
    from .analysis_exports import export_response
    try:
        download = export_response(request, kb, data)
    except (ValueError, TypeError, OverflowError) as exc:
        return JsonResponse({"ok": False, "message": str(exc)[:400]}, status=400)
    if download is not None:
        return download
    response = JsonResponse(data)
    response["Cache-Control"] = "private, no-store"
    return response


# 周期：单位 + 步长（每 N 个单位），单位决定 SQL 先截断到哪一层，步长决定一个周期多长。
_TREND_UNITS = {
    "minute": (TruncMinute, timedelta(days=1)),
    "hour": (TruncHour, timedelta(days=14)),
    "day": (TruncDay, timedelta(days=180)),
    "week": (TruncWeek, timedelta(days=730)),
    "month": (TruncMonth, timedelta(days=365 * 5)),
    "year": (TruncYear, timedelta(days=365 * 40)),
}
_TREND_UNIT_LABELS = {"minute": "分钟", "hour": "小时", "day": "天",
                      "week": "周", "month": "月", "year": "年"}
# 步长上限按单位收着给：避免“每分钟 × 99999”这种把 500 桶上限绕过去的输入
_TREND_SPAN_MAX = {"minute": 180, "hour": 72, "day": 92, "week": 26, "month": 60, "year": 20}
_TREND_LIMIT = 500
_TREND_SERIES_MAX = 8          # 一个对象一条曲线，超过就画不清了
# 旧的固定周期名（前端旧链接、既有测试还在用）
_LEGACY_PERIODS = {"10min": ("minute", 10), "hour": ("hour", 1), "day": ("day", 1),
                   "week": ("week", 1), "month": ("month", 1)}


def _trend_period(request):
    """解析 `period` + `span` → (单位, 步长)；无效返回 None。

    新调用传 period=minute|hour|day|week|month|year 与 span=N（每 N 个单位）；
    旧的 period=10min/hour/day/week/month 仍然接受（span 缺省按旧含义）。
    """
    raw = (request.GET.get("period") or "day").strip()
    span_raw = (request.GET.get("span") or "").strip()
    if raw in _LEGACY_PERIODS and not span_raw:
        return _LEGACY_PERIODS[raw]
    unit = _LEGACY_PERIODS[raw][0] if raw in _LEGACY_PERIODS else raw
    if unit not in _TREND_UNITS:
        return None
    try:
        span = int(span_raw or 1)
    except ValueError:
        return None
    return (unit, span) if 1 <= span <= _TREND_SPAN_MAX[unit] else None


def _trend_floor(value, unit):
    """截到该单位的起点对齐处（步长再单独按窗口锚点算）。"""
    value = value.replace(second=0, microsecond=0)
    if unit == "minute":
        return value
    if unit == "hour":
        return value.replace(minute=0)
    value = value.replace(hour=0, minute=0)
    if unit == "week":
        return value - timedelta(days=value.weekday())
    if unit == "month":
        return value.replace(day=1)
    if unit == "year":
        return value.replace(month=1, day=1)
    return value


def _trend_next(value, unit, span):
    if unit == "month":
        months = value.month - 1 + span
        return value.replace(year=value.year + months // 12, month=months % 12 + 1, day=1)
    if unit == "year":
        return value.replace(year=value.year + span, month=1, day=1)
    return value + {
        "minute": timedelta(minutes=span), "hour": timedelta(hours=span),
        "day": timedelta(days=span), "week": timedelta(weeks=span),
    }[unit]


def _trend_steps(start, end, unit, span):
    """窗口内的周期起点列表；超过 _TREND_LIMIT 个周期返回 None（调用方报 400）。

    锚点是窗口起点，所以“每 30 分钟”从当天 00:00 起就是 :00/:30；用户改了日期范围
    就等于换了锚点，这是有意的（不然同一个周期会随查询窗口移动）。
    """
    cursor, steps = _trend_floor(start, unit), []
    while cursor < end:
        steps.append(cursor)
        if len(steps) > _TREND_LIMIT:
            return None
        cursor = _trend_next(cursor, unit, span)
    return steps


def _trend_step_of(value, steps):
    """把 SQL 截出来的时间归到它所属的那个自定义周期。"""
    index = bisect.bisect_right(steps, value) - 1
    return steps[index] if index >= 0 else None


def _trend_label(value, unit):
    if unit == "year":
        return value.strftime("%Y")
    if unit == "month":
        return value.strftime("%Y-%m")
    if unit == "week":
        return value.strftime("%Y-%m-%d") + " 当周"
    if unit == "day":
        return value.strftime("%Y-%m-%d")
    return value.strftime("%Y-%m-%d %H:%M")


_TREND_EVERY_ONE = {"minute": "每分钟", "hour": "每小时", "day": "每天",
                    "week": "每周", "month": "每月", "year": "每年"}


def _trend_period_label(unit, span):
    if span == 1:
        return _TREND_EVERY_ONE[unit]
    return f"每 {span} {_TREND_UNIT_LABELS[unit]}"


def _finite(value):
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return round(value, 8) if math.isfinite(value) else None


def _trend_data(request, rows, fields, first, last, timezone_name, *, mapped=None, notice=None,
                columns=None, unit_field=None):
    """把若干个对象按自定义周期（每 N 个单位）对比，每个对象返回一条曲线。"""
    parsed = _trend_period(request)
    if parsed is None:
        return JsonResponse({"ok": False,
                             "message": "对比周期无效：单位限分钟/小时/天/周/月/年，"
                                        "周期长度要在允许范围内。"}, status=400)
    unit, span = parsed
    operation = request.GET.get("op", "count")
    object_field = request.GET.get("object_field", "")
    measure = request.GET.get("measure", "")
    # 对象可多选：前端重复发 object_value=A&object_value=B（值里可能带逗号，所以不用分隔符）
    objects = [value for value in dict.fromkeys(request.GET.getlist("object_value"))
               if value.strip()]
    if operation not in ("count", "sum", "avg", "min", "max"):
        return JsonResponse({"ok": False, "message": "统计方式无效。"}, status=400)
    if object_field not in fields and object_field not in ("$source_id", "$document_name"):
        return JsonResponse({"ok": False, "message": "请选择有效的对象字段。"}, status=400)
    if not objects:
        return JsonResponse({"ok": False, "message": "请输入要对比的对象，最多 200 字。"}, status=400)
    if any(len(value) > 200 for value in objects):
        return JsonResponse({"ok": False, "message": "对象内容最多 200 字。"}, status=400)
    if len(objects) > _TREND_SERIES_MAX:
        return JsonResponse({"ok": False,
                             "message": f"最多同时对比 {_TREND_SERIES_MAX} 个对象，"
                                        f"当前选了 {len(objects)} 个。"}, status=400)
    if operation != "count" and measure not in fields:
        return JsonResponse({"ok": False, "message": "请选择数值字段。"}, status=400)
    zone = _analysis_zone(timezone_name)
    try:
        end = last if last else timezone.now().astimezone(zone)
        start = first if first else end - _TREND_UNITS[unit][1]
        if start >= end:
            raise ValueError
        steps = _trend_steps(start, end, unit, span)
    except (ValueError, OverflowError):
        return JsonResponse({"ok": False, "message": "日期范围无效。"}, status=400)
    if steps is None:
        return JsonResponse({"ok": False,
                             "message": f"时间范围超过 {_TREND_LIMIT} 个周期，请缩小日期范围或拉长周期。"},
                            status=400)

    rows = _in_period(rows, start, end, mapped)
    if object_field == "$source_id":
        rows = rows.filter(external_id__in=objects).annotate(
            trend_object=Cast(F("external_id"), TextField()))
    elif object_field == "$document_name":
        rows = rows.annotate(trend_object=F("record_title")).filter(trend_object__in=objects)
    else:
        rows = rows.annotate(trend_object=Cast(_analysis_value(object_field, columns), TextField()))
        rows = rows.filter(trend_object__in=objects)

    truncate = _TREND_UNITS[unit][0]
    rows = rows.order_by().annotate(trend_bucket=truncate("record_at", tzinfo=zone))
    if operation == "count":
        grouped = rows.values("trend_object", "trend_bucket").annotate(records=Count("pk"))
    else:
        rows = rows.annotate(trend_raw=Cast(_analysis_value(measure, columns), TextField()))
        rows = rows.annotate(trend_number=Case(
            When(trend_raw__regex=NUMERIC, then=Cast(F("trend_raw"), FloatField())),
            default=Value(None), output_field=FloatField(),
        ))
        dimensions = ["trend_object", "trend_bucket"]
        if unit_field:
            # A numeric measurement in two units cannot share a scale without a verified conversion.
            rows = rows.annotate(measure_unit=Trim(Cast(TrackerText(unit_field, "values"), TextField())))
            dimensions.append("measure_unit")
        grouped = rows.values(*dimensions).annotate(
            records=Count("pk"), valid=Count("trend_number"),
            total=Sum("trend_number"), minimum=Min("trend_number"), maximum=Max("trend_number"),
        )

    # SQL 只截到基本单位（例如每分钟）；自定义步长在这里按窗口锚点再归一次
    buckets = {}
    measure_units = set()
    for group in grouped:
        if unit_field and group.get("valid"):
            measure_units.add(group["measure_unit"] or "")
            if len(measure_units) > 1:
                raise ValueError(f"所选明细的单位不一致，请先按「{unit_field}」筛选同一单位再比较。")
        step = _trend_step_of(group["trend_bucket"].astimezone(zone), steps)
        if step is None:
            continue
        current = buckets.setdefault((group["trend_object"], step),
                                     {"records": 0, "valid": 0, "total": 0.0,
                                      "minimum": None, "maximum": None})
        current["records"] += group["records"]
        if operation != "count":
            current["valid"] += group["valid"]
            current["total"] += group["total"] or 0
            if group["minimum"] is not None:
                current["minimum"] = (group["minimum"] if current["minimum"] is None
                                      else min(current["minimum"], group["minimum"]))
            if group["maximum"] is not None:
                current["maximum"] = (group["maximum"] if current["maximum"] is None
                                      else max(current["maximum"], group["maximum"]))

    def value_of(data):
        if data is None:
            return None
        if operation == "count":
            return data["records"]
        if not data["valid"]:
            return None
        if operation == "sum":
            return _finite(data["total"])
        if operation == "avg":
            return _finite(data["total"] / data["valid"])
        return _finite(data["minimum" if operation == "min" else "maximum"])

    series = []
    for name in objects:
        points, previous = [], None
        for cursor in steps:
            data = buckets.get((name, cursor))
            value = value_of(data)
            change = _finite(value - previous) if value is not None and previous is not None else None
            if change is not None and previous != 0:
                change_pct, comparison = _finite(change / abs(previous) * 100), "available"
            elif value is None:
                change_pct, comparison = None, "no_value"
            elif previous is None:
                change_pct, comparison = None, "no_previous_value"
            else:
                change_pct, comparison = None, "zero_baseline"
            points.append({
                "bucket": cursor.isoformat(), "label": _trend_label(cursor, unit),
                "value": value, "records": data["records"] if data else 0,
                "valid_numeric_values": data["valid"] if data and operation != "count" else None,
                "change": change, "change_pct": change_pct, "comparison": comparison,
            })
            previous = value
        series.append({"object_value": name, "points": points,
                       "records": sum(point["records"] for point in points)})

    response = JsonResponse({
        "ok": True, "kind": "trend", "period": unit, "period_unit": unit, "span": span,
        "period_label": _trend_period_label(unit, span), "operation": operation,
        "object_field": object_field, "object_value": objects[0], "object_values": objects,
        "series": series, "points": series[0]["points"], "bucket_count": len(series[0]["points"]),
        "measure": measure, "timezone": str(zone),
        **({"measure_unit": next(iter(measure_units))} if measure_units and "" not in measure_units else {}),
        "range_from": start.isoformat(), "range_to": end.isoformat(),
        "span_max": _TREND_SPAN_MAX[unit], "series_max": _TREND_SERIES_MAX,
        "notice": notice or "按记录更新时间比较已完成记录；缺失周期不补零。覆盖更新的数据源只保留当前快照。",
    })
    response["Cache-Control"] = "private, no-store"
    return response
