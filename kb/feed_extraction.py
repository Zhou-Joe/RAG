"""Derive tracker fields from an individual saved collection snapshot, without running its feed."""
import json
import logging
import threading
from datetime import timedelta

from django.db import connection, transaction
from django.db.models import Prefetch, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import trace
from .active_fields import extraction_fields
from .db_retry import retry_on_db_lock
from .models import FeedRowExtraction, KbTracker, KnowledgeFeed, TrackerRow
from .personal_services import scoped_worker
from .tracker import extract_text, extracted_value
from .tracker_subtables import write_approved

log = logging.getLogger(__name__)
BUSY = ("pending", "running")


def with_progress(rows):
    """Only the management UI sees work-in-progress. Reports still see the last published values."""
    return rows.annotate(
        extraction_state=Coalesce("feed_extraction__status", "status"),
        extraction_stamp=Coalesce("feed_extraction__updated_at", "updated_at"),
    )


def _fields(tracker, row, missing_only, visible):
    job = getattr(row, "feed_extraction", None)
    derived = set(job.derived_fields if job else ())
    # Older snapshots may predate the feed's field catalog. Protect their original keys too.
    collected = set(row.feed.report_fields) | (row.values.keys() - derived)
    collected.update(field.get("label") for field in row.feed.adapter_spec.get("body_fields", []))
    collected.update(("标题", "更新时间", "来源链接", "采集时间", "来源ID"))
    if row.event_time_rule.get("field"):
        collected.add(row.event_time_rule["field"])
    source = {k: v for k, v in row.values.items() if k in visible and k in collected}
    fields = []
    for field in tracker.fields:
        key = field["label"]
        if key not in visible or key in collected or key in row.field_sources:
            continue
        if missing_only and row.values.get(key) not in (None, "", [], "[]"):
            continue
        fields.append(field)
    return source, fields


@retry_on_db_lock()
@transaction.atomic
def queue(tracker, scoped_rows, ids=None):
    """Queue selected records or just missing fields across all saved batches."""
    tracker = KbTracker.objects.select_for_update().select_related("kb").get(pk=tracker.pk)
    visible = set(extraction_fields(tracker.kb, tracker))
    if not visible:
        raise ValueError("请先启用追踪表并配置可见的抽取字段。")
    rows = scoped_rows.filter(tracker=tracker, feed__kb=tracker.kb, document__isnull=True,
                              item__isnull=True, source_row__isnull=True, status="done")
    if ids is not None:
        rows = rows.filter(pk__in=ids)
    # A large feed may have thousands of rows sharing one adapter. Only load its
    # field catalog, and avoid repeating the entire configuration on every row.
    catalog = KnowledgeFeed.objects.only("report_fields", "adapter_spec")
    rows = (rows.select_related("feed_extraction").prefetch_related(Prefetch("feed", queryset=catalog))
            .only("feed_id", "values", "field_sources", "event_time_rule",
                  "feed_extraction__derived_fields", "feed_extraction__status").order_by("pk"))
    eligible, seen, no_source = [], 0, False
    for row in rows.iterator(chunk_size=250):
        seen += 1
        job = getattr(row, "feed_extraction", None)
        if job and job.status in BUSY:
            if ids is not None:
                raise ValueError("所选记录仍在抽取中，请稍后重试。")
            continue
        source, fields = _fields(tracker, row, ids is None, visible)
        if not fields:
            if ids is not None:
                raise ValueError("采集原字段会保留。请在抽取配置中新增要提炼的字段或明细子表，保存后重试。")
            continue
        if not source:
            no_source = True
            continue
        eligible.append(row.pk)
    if ids is not None and seen != len(ids):
        raise ValueError("部分采集记录不存在或不可用，请刷新后重试。")
    if no_source and (ids is not None or not eligible):
        raise ValueError("记录没有可用于抽取的可见采集字段，请检查字段显示设置。")
    if not eligible:
        return 0
    stamp = timezone.now()
    FeedRowExtraction.objects.bulk_create(
        [FeedRowExtraction(row_id=pk, status="pending", updated_at=stamp) for pk in eligible],
        update_conflicts=True, unique_fields=["row"], update_fields=["status", "updated_at", "error"],
    )
    transaction.on_commit(lambda: run_async(eligible, stamp, ids is None))
    return len(eligible)


@retry_on_db_lock()
@transaction.atomic
def _publish(row, active, visible, changes, checks):
    from .tracker_reference_config import assert_current
    tracker = row.tracker
    live = assert_current(tracker, lock=True)
    if (live.schema_version != tracker.schema_version or live.instruction != tracker.instruction
            or set(extraction_fields(live.kb, live)) != visible):
        raise ValueError("抽取配置已变化，请按新配置重新抽取。")
    for check in checks:
        check()
    target = TrackerRow.objects.filter(pk=row.pk, tracker=live, status="done", feed_id=row.feed_id,
                                       updated_at=row.updated_at, values=row.values, field_sources=row.field_sources)
    derived = sorted(set(row.feed_extraction.derived_fields).union(changes))
    if not active.update(status="done", derived_fields=derived, updated_at=timezone.now()):
        return
    if not write_approved(tracker, target, {**row.values, **changes}, live=live,
                          learn_labels=changes.keys(), schema_version=live.schema_version):
        raise ValueError("原记录已变化，已保留最新值，请重新抽取。")


def extract(pk, stamp, missing_only, *, retry_config=True):
    jobs = FeedRowExtraction.objects.filter(row_id=pk)
    started = timezone.now()
    if not jobs.filter(status="pending", updated_at=stamp).update(status="running", updated_at=started):
        return
    active = jobs.filter(status="running", updated_at=started)

    def keep_alive():
        nonlocal active
        now = timezone.now()
        if not active.update(updated_at=now):
            raise ValueError("采集记录已变化。")
        active = jobs.filter(status="running", updated_at=now)

    row = None
    try:
        row = (TrackerRow.objects.select_related("tracker__kb", "feed", "feed_extraction")
               .filter(pk=pk, feed_extraction__status="running", feed_extraction__updated_at=started).first())
        if not row:
            return  # Replaced or deleted between claiming the work and reading the snapshot.
        tracker = row.tracker
        visible = set(extraction_fields(tracker.kb, tracker))
        source, fields = _fields(tracker, row, missing_only, visible)
        if not source or not fields or row.feed.kb_id != tracker.kb_id or row.status != "done":
            raise ValueError("采集记录或抽取配置已变化，请刷新后重试。")
        trace.start("抽取字段", str(source.get("标题") or "采集记录"), row=pk, tracker=tracker.pk,
                    kb=tracker.kb_id, fields=[f["label"] for f in fields])
        body = json.dumps(source, ensure_ascii=False)
        checks = []
        if tracker.reference_config:
            from .tracker_record_research import extract_record
            data, _ = extract_record(tracker, row, None, fields, seed=body, before_save=checks,
                                     name=str(source.get("标题") or "采集记录"),
                                     instruction=tracker.instruction, keep_alive=keep_alive)
        else:
            data = extract_text(tracker.kb.name, fields, tracker.instruction, body, None, keep_alive)
        changes = {}
        for field in fields:
            key = field["label"]
            if key not in data or data[key] in (None, "", []):
                continue
            value = extracted_value(field, data[key], visible)
            if value not in ("", "[]", "{}", "null"):
                changes[key] = value
        if not changes:
            raise ValueError("未能从已保存的采集字段提炼出内容，请检查材料和抽取要求。")
        _publish(row, active, visible, changes, checks)
        trace.finish()
    except Exception as exc:
        trace.finish(str(exc))
        if retry_config and row is not None and isinstance(exc, ValueError):
            tracker = row.tracker
            changed = KbTracker.objects.filter(pk=tracker.pk, enabled=True).exclude(
                schema_version=tracker.schema_version, instruction=tracker.instruction,
                reference_version=tracker.reference_version)
            if changed.exists():
                stamp = timezone.now()
                if active.filter(row__updated_at=row.updated_at, row__values=row.values,
                                 row__field_sources=row.field_sources).update(status="pending", updated_at=stamp):
                    # Retry once from a fresh source snapshot in the same worker.
                    return extract(pk, stamp, missing_only, retry_config=False)
        active.update(status="failed", updated_at=timezone.now(), error=str(exc)[:300])


def run_async(ids, stamp, missing_only):
    def worker():
        try:
            for pk in ids:
                try:
                    extract(pk, stamp, missing_only)
                except Exception:
                    log.exception("采集记录抽取失败 row=%s", pk)
        finally:
            connection.close()
    threading.Thread(target=scoped_worker(worker), daemon=True).start()


def recover_stalled(tracker):
    now = timezone.now()
    jobs = FeedRowExtraction.objects.filter(row__tracker=tracker)
    cutoff = now - timedelta(minutes=20)
    stale = Q(status="running", updated_at__lt=cutoff)
    if not jobs.filter(status="running", updated_at__gte=cutoff).exists():
        stale |= Q(status="pending", updated_at__lt=cutoff)
    if jobs.filter(stale).exists():
        jobs.filter(stale).update(status="failed", updated_at=now, error="抽取中断，请重试。")
