"""Project rows are projections of the register and its current source documents."""
import json
import logging

from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone

from . import archive, tracker_subtables
from .models import ArchivePolicy, ArchiveProject, ArchiveRecord, KbTracker, KnowledgeBase, TrackerItem, TrackerRow

log = logging.getLogger(__name__)
DOCUMENTS = "归档文档"
NAMES = {"项目名", "项目名称", "项目", "project", "project name"}
CODES = {"项目编号", "项目号", "编号", "project number", "project no", "project no.", "project code"}
COUNTS = {"文件数", "文档数", "文档数量", "文件数量"}
BOM = {"bom", "物料表", "物料清单", "材料明细表"}
PARTS = dict(item="项号", qty="数量", description="描述", part_no="零件号", drawing="图号",
             vendor_no="供应商编号", wdc="WDC", material="材料", finish="表面处理", standard="标准",
             manufacturer="制造商")


def enabled(kb_id):
    return ArchivePolicy.objects.filter(kb_id=kb_id, registry=True).exists()


def _columns(tracker, projects):
    """Seed an empty tracker once. Saving an explicit schema takes over column selection."""
    if any(not f.get("archive_default") for f in tracker.fields):
        return
    names = dict.fromkeys(["项目名称", "项目编号", *[f["label"] for f in tracker.fields],
                           *(k for project in projects for k in project.fields)])
    names.pop(DOCUMENTS, None)
    names.pop("文档数", None)
    detail = next((f for f in tracker.fields if f["label"] == DOCUMENTS), {
        "label": DOCUMENTS, "type": "subtable", "auto": True, "archive_default": True,
        "fields": [{"label": k, "type": "text"} for k in ("文件名", "文档类型")],
    })
    fields = [{"label": k, "archive_default": True} for k in [*names, "文档数"]] + [detail]
    if fields != tracker.fields:
        tracker.fields = fields
        tracker.save(update_fields=["fields", "updated_at"])


def _text(value):
    if isinstance(value, list):
        return "；".join(map(str, value))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return "" if value is None else str(value).strip()


def _project_value(project, key, count):
    label = key.casefold()
    if label in NAMES:
        return project.name
    if label in CODES:
        return project.code
    if label in COUNTS:
        return str(count)
    if key in project.fields or key in project.locked:
        return _text(project.fields.get(key))
    return None


def _read(record):
    """Use the short/deep reading first. Don't attribute shared document facts to every project."""
    info = {"文件名": record.document.original_name, "文档类型": archive.KINDS.get(record.kind, "未分析")}
    if len(record.projects.all()) != 1:
        return info, []
    values, parts = {}, []
    for section in record.result.get("sections", []):
        for key, value in section.get("fields", {}).items():
            if _text(value):
                values.setdefault(key, {})[_text(value)] = None
    for sheet in record.sheets.all():
        title = sheet.data.get("title", {})
        for field, label in (("drawing", "图号"), ("title", "图名"), ("revision", "版本")):
            if title.get(field):
                values.setdefault(label, {})[title[field]] = None
        for part in sheet.data.get("bom", []):
            parts.append({"文件名": info["文件名"], "页码": sheet.page,
                          **{label: part[k] for k, label in PARTS.items() if part.get(k)}})
    return {**{key: "；".join(entries) for key, entries in values.items()}, **info}, parts


def _plan(project, record, tracker, info, parts):
    if len(record.projects.all()) != 1:
        return []
    fields = []
    for f in tracker.fields:
        key = f["label"]
        if f.get("archive_default") or f.get("spreadsheet"):
            continue
        if f.get("type") == "subtable":
            if key == DOCUMENTS or (key.casefold() in BOM and parts):
                continue
        elif _project_value(project, key, 0) is not None or key in info:
            continue
        fields.append(f)
    return fields


def _key(tracker, record, fields):
    return archive.digest(json.dumps([record.source_digest, tracker.pk, tracker.schema_version,
                                     tracker.instruction, [f["label"] for f in fields]]))


def _reading(project, record, tracker, info, parts, retry):
    fields = _plan(project, record, tracker, info, parts)
    if not fields:
        if record.tracker_state in ("pending", "running"):
            ArchiveRecord.objects.filter(pk=record.pk).update(tracker_state=None)
        return {}, None
    key = _key(tracker, record, fields)
    data = record.tracker_data or {}
    state = record.tracker_state
    if retry or data.get("key") != key or not state:
        state, data = "pending", {"key": key}
        ArchiveRecord.objects.filter(pk=record.pk).update(tracker_data=data, tracker_state=state)
    return data.get("values", {}), state


def _publish(tracker, project, retry):
    records = list(project.records.all())
    if not records:
        tracker.items.filter(project=project).delete()
        return
    item, _ = TrackerItem.objects.get_or_create(tracker=tracker, project=project, defaults={"name": project.name})
    renamed = item.name != project.name
    if renamed:
        item.name = project.name
        item.save(update_fields=["name"])
    row, _ = TrackerRow.objects.select_for_update().get_or_create(tracker=tracker, item=item)
    fields = {f["label"]: f for f in tracker.fields if not f.get("spreadsheet")}
    values, sources, states = {}, {}, set()
    details = {key: [] for key, f in fields.items() if f.get("type") == "subtable"}
    for record in records:
        info, parts = _read(record)
        reading, state = _reading(project, record, tracker, info, parts, retry)
        states.add(state)
        for key, field in fields.items():
            if key in details:
                rows = ([info] if key == DOCUMENTS else parts if key.casefold() in BOM and parts
                        else reading.get(key, []))
                details[key].extend(rows)
            else:
                # Newer non-empty readings supersede older ones. The register wins below.
                text = _text(info.get(key, reading.get(key)))
                if text:
                    values[key] = text
                    sources[key] = [{"doc_id": str(record.document_id)}]
    for key in fields:
        value = _project_value(project, key, len(records))
        if key in details:
            try:
                values[key] = tracker_subtables.normalize_detail(details[key], fields[key], fields)
            except ValueError:
                # A legacy subtable schema cannot prevent a document from being filed.
                values[key] = "[]"
                states.add("failed")
        elif value is not None:
            values[key] = value
            sources.pop(key, None)
        else:
            values.setdefault(key, "")
        if key in row.field_sources and row.field_sources[key] is None:
            values[key] = row.values.get(key, "")
            sources[key] = None

    status = "failed" if "failed" in states else "done"
    if states.intersection({"pending", "running"}):
        status = "pending"
    updates = dict(status=status, schema_version=tracker.schema_version, field_sources=sources,
                   proposed_values={}, proposed_sources={}, error="部分文档抽取失败，可重试。" if status == "failed" else "")
    if not renamed and row.values == values and all(getattr(row, k) == v for k, v in updates.items()):
        return
    tracker_subtables.write_approved(tracker, TrackerRow.objects.filter(pk=row.pk), values,
                                     live=tracker, updated_at=timezone.now(), **updates)
    tracker.refresh_from_db(fields=["fields"])


@transaction.atomic
def sync(kb, ids=None, *, retry=False):
    if (ids is not None and not ids) or not enabled(kb.pk):
        return
    projects = ArchiveProject.objects.filter(kb=kb)
    if ids is not None:
        projects = projects.filter(pk__in=ids)
    records = (ArchiveRecord.objects.select_related("document").defer("document__md_content", "document__html_content")
               .prefetch_related("projects", "sheets").order_by("document__created_at", "document_id"))
    projects = list(projects.prefetch_related(Prefetch("records", queryset=records)))
    if not projects:
        return
    tracker, _ = KbTracker.objects.select_for_update().get_or_create(kb=kb, defaults={"enabled": True})
    if not tracker.enabled:
        return
    _columns(tracker, projects)
    for project in projects:
        _publish(tracker, project, retry)
    if ArchiveRecord.objects.filter(projects__in=projects, tracker_state="pending").exists():
        from .ingestion import start
        transaction.on_commit(start, robust=True)


def recover():
    ArchiveRecord.objects.filter(tracker_state="running").update(tracker_state="pending")
    for policy in ArchivePolicy.objects.filter(registry=True).select_related("kb"):
        sync(policy.kb)


def source_deleting(sender, instance, **kwargs):
    """Remember links before Django removes the archive membership through table."""
    projects = list(instance.projects.filter(kb__archive_policy__registry=True).values_list("kb_id", "pk"))
    if not projects:
        return

    def refresh():
        for kb in KnowledgeBase.objects.filter(pk__in={k for k, _ in projects}):
            sync(kb, {pk for k, pk in projects if k == kb.pk})

    transaction.on_commit(refresh, robust=True)


def run_next():
    """The archive worker only asks for extra configured fields missing from the reading."""
    record = (ArchiveRecord.objects.filter(tracker_state="pending", document__status="completed",
              projects__kb__archive_policy__registry=True, projects__kb__tracker__enabled=True)
              .exclude(status__in=archive.ACTIVE).select_related("document__kb__parent").order_by("pk").first())
    if not record:
        return False
    claim = ArchiveRecord.objects.filter(pk=record.pk, tracker_state="pending", tracker_data=record.tracker_data,
                                         attempt=record.attempt)
    if not claim.update(tracker_state="running"):
        return True
    doc = record.document
    kb = archive.root(doc)
    data = record.tracker_data
    try:
        from .personal_services import document_routes, use_routes
        from .tracker import _extract_document
        tracker = KbTracker.objects.get(kb=kb, enabled=True)
        fields = _plan(record.projects.get(), record, tracker, *_read(record))
        if not fields or _key(tracker, record, fields) != data["key"]:
            state = None
        else:
            tracker.fields = fields
            with use_routes(document_routes(doc.pk)):
                raw = _extract_document(doc, tracker, None, lambda: None)
            values = {}
            for f in fields:
                key = f["label"]
                v = raw.get(key)
                if f.get("type") == "subtable":
                    values[key] = json.loads(tracker_subtables.normalize_detail(v or [], f))
                else:
                    values[key] = _text(v)
            data["values"] = values
            state = "done"
    except Exception:
        log.exception("Project tracker reading failed for document %s", doc.pk)
        state = "failed"
    with transaction.atomic():
        current = ArchiveRecord.objects.select_for_update().filter(pk=record.pk, tracker_state="running").first()
        if current and current.tracker_data.get("key") == data["key"]:
            if current.attempt != record.attempt:
                state, data = "pending", current.tracker_data
            ArchiveRecord.objects.filter(pk=current.pk).update(tracker_state=state, tracker_data=data)
            sync(kb, set(current.projects.values_list("pk", flat=True)))
    return True
