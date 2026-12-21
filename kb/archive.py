"""A durable optional lane for classifying already published reference documents."""
from collections import defaultdict
from itertools import islice
import logging
import uuid

from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document, DrawingSheet
from .publication import digest

log = logging.getLogger(__name__)
KINDS = {
    "manual": "手册", "drawing": "工程图纸", "inspection": "检验报告",
    "certificate": "材料证书", "photo": "照片", "spreadsheet": "电子表格",
    "mixed": "混合文档", "other": "其他文档",
}


def supported(kb):
    return (not kb.parent_id and kb.category == "manual" and kb.purpose in ("", "documents")
            and not kb.table_query and not kb.feeds.exists())


def root(doc):
    return doc.kb.parent if doc.kb.parent_id else doc.kb


def remember_path(kb, doc, path):
    """A relative folder name is a hint, never a storage path or project identity."""
    if not ArchivePolicy.objects.filter(kb=kb, enabled=True).exists():
        return
    parts = path.replace("\\", "/").split("/")
    if (len(parts) > 1 and len(path) <= 600 and parts[-1] == doc.original_name
            and all(p not in ("", ".", "..") and ":" not in p and p.isprintable() for p in parts)):
        ArchiveRecord.objects.create(document=doc, source_path=path, status="waiting")


def documents(kb, libraries):
    """Callers supply visible (or writable) libraries. Never broaden an actor's access."""
    scope = libraries.filter(parent=kb) if kb.is_folder else libraries.filter(pk=kb.pk)
    return Document.objects.filter(kb__in=scope, status=Document.Status.COMPLETED)


def project_for(kb, name, code=""):
    name = " ".join(name.split())
    if not name or len(name) > 180:
        raise ValueError("请填写不超过 180 字的项目名称。")
    key = (code or name).casefold()
    if len(key) > 180:
        raise ValueError("项目名称过长。")
    return ArchiveProject.objects.get_or_create(kb=kb, key=key, defaults={"name": name})[0]


def project_hints(kb, docs):
    """Only use confirmed links visible to this viewer. Never persist inferred cross-document links."""
    records = ArchiveRecord.objects.filter(document__in=docs, status="ready").prefetch_related("projects")
    linked = defaultdict(set)
    unfiled = []
    for item in records.only("result", "project_locked"):
        hint = item.result.get("suggestion", {})
        projects = {p for p in item.projects.all() if p.kb_id == kb.pk}
        if projects and (item.project_locked or hint.get("exact")):
            for signal in item.result.get("signals", []):
                linked[signal].update(projects)
        elif not projects and not item.project_locked and not hint.get("name") and not hint.get("ambiguous"):
            unfiled.append(item)
    hints = {}
    for item in unfiled:
        signals = [s for s in item.result.get("signals", []) if s in linked]
        matches = set().union(*(linked[s] for s in signals))
        if len(matches) == 1:
            project = matches.pop()
            hints[item.pk] = {"target": project.pk, "name": project.name,
                              "reason": "与已归档资料匹配，需人工确认。", "quote": " · ".join(signals[:3])}
    return hints


def queue(docs):
    """Invalidate outstanding work. Reanalysis never edits the document or its tracker row."""
    total = 0
    with transaction.atomic():
        ids = docs.order_by("pk").values_list("pk", flat=True).iterator(chunk_size=300)
        while batch := list(islice(ids, 300)):
            ArchiveRecord.objects.bulk_create([ArchiveRecord(document_id=pk) for pk in batch],
                                              ignore_conflicts=True)
            total += ArchiveRecord.objects.filter(document_id__in=batch).update(
                attempt=uuid.uuid4(), status="pending", updated_at=timezone.now())
    return total


def document_ready(doc):
    """A scheduling error must not roll back the already processed source."""
    try:
        with transaction.atomic():
            _schedule(doc)
    except Exception:
        log.exception("Could not schedule archive analysis for document %s", doc.pk)


def _schedule(doc):
    kb = root(doc)
    if kb.category != "manual" or kb.purpose not in ("", "documents"):
        return
    policy = ArchivePolicy.objects.filter(kb=kb, enabled=True).first()
    if policy and supported(kb):
        queue(Document.objects.filter(pk=doc.pk, status="completed"))
    else:
        ArchiveRecord.objects.filter(document=doc).exclude(source_digest=digest(doc.md_content)).update(
            status="waiting", attempt=uuid.uuid4())


def _publish(record, doc, policy, result, drawings):
    with transaction.atomic():
        current = Document.objects.select_for_update().filter(pk=doc.pk, status="completed").first()
        if current is None:
            ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt, status="running").update(status="waiting")
            return
        item = ArchiveRecord.objects.select_for_update().filter(
            pk=record.pk, attempt=record.attempt, status="running").first()
        if not item:
            return
        if (current.md_content != doc.md_content or current.file.name != doc.file.name
                or current.kb_id != doc.kb_id or not ArchivePolicy.objects.filter(
                    kb_id=policy.kb_id, enabled=True, pre_read=policy.pre_read, suggest=policy.suggest,
                    auto_file=policy.auto_file, instructions=policy.instructions).exists()):
            item.status = "waiting"
            item.save(update_fields=["status", "updated_at"])
            return
        item.kind = result["kind"]
        item.source_digest = digest(doc.md_content)
        item.result = result
        item.status = "ready"
        suggestion = result.get("suggestion", {})
        if not item.project_locked:
            if policy.auto_file and policy.suggest and suggestion.get("exact") and not result["warnings"]:
                code = suggestion["code"]
                item.projects.set([project_for(policy.kb, code, code)])
            else:
                item.projects.clear()
        sheet_ids = []
        for page, image, data in drawings:
            # Existing corrections may have been saved while analysis was running.
            sheet, _ = DrawingSheet.objects.get_or_create(
                document=doc, page=page, image=image, defaults={"data": data})
            sheet_ids.append(sheet.pk)
        item.sheets.set(sheet_ids)
        item.save()


def run_next():
    pending = ArchiveRecord.objects.filter(status="pending", document__status="completed")
    record = pending.select_related("document__kb__parent").order_by("updated_at", "pk").first()
    if not record:
        return False
    active = ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt)
    if not active.filter(status="pending").update(status="running", updated_at=timezone.now()):
        return True
    try:
        from .archive_reader import analyze
        from .personal_services import document_routes, use_routes
        doc = record.document
        kb = root(doc)
        policy = ArchivePolicy.objects.filter(kb=kb, enabled=True).first()
        if not policy or not supported(kb):
            active.update(status="waiting")
            return True
        with use_routes(document_routes(doc.pk)):
            result, drawings = analyze(record, doc, policy)
        _publish(record, doc, policy, result, drawings)
    except Exception:
        log.exception("Reference archive analysis failed for document %s", record.document_id)
        active.filter(status="running").update(status="failed", updated_at=timezone.now())
    return True


def drain():
    try:
        while run_next():
            close_old_connections()
    except Exception:
        log.exception("Reference archive queue interrupted")
    finally:
        close_old_connections()
