"""A durable optional lane for classifying already published reference documents."""
from collections import defaultdict
from itertools import islice
import logging
import re
import uuid

from django.db import close_old_connections, transaction
from django.utils import timezone

from .models import ArchivePolicy, ArchiveProject, ArchiveRecord, Document, DrawingSheet, TrackerItem
from .publication import digest

log = logging.getLogger(__name__)
KINDS = {
    "manual": "手册", "drawing": "工程图纸", "inspection": "检验报告",
    "certificate": "材料证书", "photo": "照片", "spreadsheet": "电子表格",
    "mixed": "混合文档", "other": "其他文档",
}
# What the filed documents say about a project. A manager may type any of it; the comparison fills the rest.
REGISTER_FIELDS = {"name": 180, "code": 80, "location": 300, "period": 120, "summary": 600}
REGISTER_LABELS = {"name": "项目名", "code": "编号", "location": "施工地点", "period": "项目进行时间",
                   "contractors": "施工方", "suppliers": "材料供应商", "summary": "阶段与范围"}
CONFLICT = "文件上的项目编号与所匹配的项目不一致，需人工确认。"
UNMATCHED = "项目信息表对照未完成，请稍后重试。"
# A comparison in progress is told apart from a full analysis so a restart can send each back to its own queue.
RUNNING = ("running", "checking")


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


def queue_register(docs):
    """Compare documents that were already read with the register. Nothing is read a second time."""
    saved = {doc: (pk, stamp) for doc, pk, stamp in ArchiveRecord.objects.filter(
        document__in=docs, status="ready").values_list("document_id", "pk", "source_digest")}
    fresh = [saved[pk][0] for pk, text in docs.filter(pk__in=saved).order_by("pk").values_list("pk", "md_content").iterator(chunk_size=100)
             if saved[pk][1] == digest(text)]
    if not fresh:
        return 0
    return ArchiveRecord.objects.filter(pk__in=fresh, status="ready").update(
        status="matching", attempt=uuid.uuid4(), updated_at=timezone.now())


def seed_register(kb, docs):
    """Records the manager grouped by hand open the register: each record name becomes a project."""
    groups = defaultdict(list)
    for pk, item in docs.filter(tracker_item__isnull=False).values_list("pk", "tracker_item_id").iterator(chunk_size=200):
        groups[item].append(pk)
    opened, filed = 0, 0
    with transaction.atomic():
        for item_id, ids in groups.items():
            name = TrackerItem.objects.filter(pk=item_id, tracker__kb=kb).values_list("name", flat=True).first()
            if not name:
                continue
            row, created = ArchiveProject.objects.get_or_create(
                kb=kb, key=f"record:{item_id}", defaults={"name": name[:REGISTER_FIELDS["name"]]})
            ArchiveRecord.objects.bulk_create([ArchiveRecord(document_id=pk) for pk in ids], ignore_conflicts=True)
            # Membership chosen by hand: the comparison adds what a document says, but never moves it.
            for record in ArchiveRecord.objects.filter(document_id__in=ids):
                record.projects.set([row])
                record.project_locked = True
                record.save(update_fields=["project_locked", "updated_at"])
            opened += created
            filed += len(ids)
    return opened, filed


def distinct(*groups, size, cap):
    """In order of appearance, ignoring case: one document never removes what another added."""
    seen, result = set(), []
    for group in groups:
        for item in group if isinstance(group, list) else []:
            value = " ".join(str(item).split())[:size]
            if value and value.casefold() not in seen:
                seen.add(value.casefold())
                result.append(value)
    return result[:cap]


def clean_facts(value):
    """Short strings only; whatever else the model wrote in their place is dropped."""
    value = value if isinstance(value, dict) else {}
    facts = {key: " ".join(value[key].split())[:limit] if isinstance(value.get(key), str) else ""
             for key, limit in REGISTER_FIELDS.items()}
    # A name is a few words: a reply that ran on into a description keeps its first clause.
    facts["name"] = re.split(r"[;；.。\n]", facts["name"])[0].strip()[:80]
    # Who builds and who supplies are told apart once, by the comparison; here only the shape is checked.
    for key in ("contractors", "suppliers"):
        facts[key] = distinct(value.get(key), size=120, cap=40)
    return facts


def project_info(project):
    """What a lookup may read. A project that only has its name contributes nothing."""
    info = {key: getattr(project, key) for key in REGISTER_FIELDS if key != "name" and getattr(project, key)}
    for key in ("contractors", "suppliers"):
        if getattr(project, key):
            info[key] = getattr(project, key)[:20]
    return info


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


def _merge(row, values, names=()):
    """Fill what is missing and apply what the document corrects. A manager's edit is left alone, and a
    project keeps the name and the scope it was first given: changing either is a manager's decision."""
    locked = set(row.locked) if isinstance(row.locked, list) else set()
    for key in REGISTER_FIELDS:
        value = values[key]
        current = getattr(row, key)
        if not value or key in locked or value.casefold() == current.casefold():
            continue
        if key not in ("name", "summary") or not current:
            setattr(row, key, value)
    # Every name a document used for this project helps the next comparison recognise it.
    row.aliases = [name for name in distinct(row.aliases, names, size=120, cap=30)
                   if name.casefold() != row.name.casefold()]
    for key in ("contractors", "suppliers"):
        if key not in locked:
            setattr(row, key, distinct(getattr(row, key), values[key], size=120, cap=40))


def _file_in_register(policy, item, result):
    """File one document by its comparison with the register. A printed project ID outranks the comparison."""
    decision = result.get("registry") or {}
    if decision.get("error"):
        return None
    facts = clean_facts(decision.get("facts"))
    code = (result.get("suggestion") or {}).get("code", "")
    printed = code.casefold()
    if code:
        facts["code"] = code  # the printed ID can be checked; what the model read cannot
    rows = {row.pk: row for row in ArchiveProject.objects.select_for_update().filter(kb=policy.kb)}
    linked = set(item.projects.values_list("pk", flat=True))
    if item.project_locked:
        chosen = next((rows[pk] for pk in linked if pk in rows), None)
        if chosen is not None:
            _merge(chosen, facts, names=[facts["name"]])
            chosen.save()
        return None
    pick = decision.get("match") if type(decision.get("match")) is int else None
    target = rows.get(pick)
    candidate = rows.get(decision.get("candidate")) if type(decision.get("candidate")) is int else None
    if printed:
        by_code = next((row for row in rows.values() if row.code.casefold() == printed
                        or not row.code and row.key.casefold() == printed), None)
        if by_code is not None:
            target, candidate = by_code, None
        elif target is not None and target.code:
            result["warnings"] = list(dict.fromkeys([*result.get("warnings", []), CONFLICT]))
            candidate, target = target, None
            decision.update(match=None, candidate=candidate.pk)
    if target is None and candidate is None and (facts["name"] or code):
        # What the document starts: named by what it says, keyed by the ID it carries.
        target = project_for(policy.kb, facts["name"] or code, facts["code"])
    if target is None:
        decision["project"] = None
        return None
    values = clean_facts(decision.get("row")) or dict(facts)
    values["code"] = values["code"] or facts["code"]
    _merge(target, values, names=[facts["name"]])
    target.save()
    decision["project"] = target.pk
    return target


def _publish(record, doc, policy, result, drawings=None):
    with transaction.atomic():
        current = Document.objects.select_for_update().filter(pk=doc.pk, status="completed").first()
        if current is None:
            ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt, status__in=RUNNING).update(status="waiting")
            return
        item = ArchiveRecord.objects.select_for_update().filter(
            pk=record.pk, attempt=record.attempt, status__in=RUNNING).first()
        if not item:
            return
        if (current.md_content != doc.md_content or current.file.name != doc.file.name
                or current.kb_id != doc.kb_id or not ArchivePolicy.objects.filter(
                    kb_id=policy.kb_id, enabled=True, pre_read=policy.pre_read, suggest=policy.suggest,
                    auto_file=policy.auto_file, instructions=policy.instructions, registry=policy.registry).exists()):
            item.status = "waiting"
            item.save(update_fields=["status", "updated_at"])
            return
        item.kind = result["kind"]
        compared = policy.registry and policy.suggest and result.get("registry")
        # A comparison that did not finish teaches nothing: the filing stays as it was.
        undecided = bool(compared and result["registry"].get("error"))
        filed = _file_in_register(policy, item, result) if compared and not undecided else None
        item.source_digest = digest(doc.md_content)
        item.result = result
        item.status = "ready"
        suggestion = result.get("suggestion", {})
        if not item.project_locked and not undecided:
            if filed is not None:
                item.projects.set([filed])
            elif policy.auto_file and policy.suggest and suggestion.get("exact") and not result["warnings"]:
                code = suggestion["code"]
                item.projects.set([project_for(policy.kb, code, code)])
            else:
                item.projects.clear()
        if drawings is not None:
            sheet_ids = []
            for page, image, data in drawings:
                # Existing corrections may have been saved while analysis was running.
                sheet, _ = DrawingSheet.objects.get_or_create(
                    document=doc, page=page, image=image, defaults={"data": data})
                sheet_ids.append(sheet.pk)
            item.sheets.set(sheet_ids)
        item.save()


def recover():
    """Called when the worker starts: nothing it stopped can still be running."""
    ArchiveRecord.objects.filter(status="running").update(status="pending")
    # An interrupted comparison goes back to the comparisons, not to a full analysis of the document.
    ArchiveRecord.objects.filter(status="checking").update(status="matching")


def run_next():
    pending = ArchiveRecord.objects.filter(status__in=("pending", "matching"), document__status="completed")
    record = pending.select_related("document__kb__parent").order_by("updated_at", "pk").first()
    if not record:
        return False
    active = ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt)
    register_only = record.status == "matching"
    if not active.filter(status__in=("pending", "matching")).update(
            status="checking" if register_only else "running", updated_at=timezone.now()):
        return True
    try:
        from .archive_reader import UNMATCHED, analyze, registry
        from .personal_services import document_routes, use_routes
        doc = record.document
        kb = root(doc)
        policy = ArchivePolicy.objects.filter(kb=kb, enabled=True).first()
        if not policy or not supported(kb) or register_only and not (policy.registry and policy.suggest):
            active.update(status="ready" if register_only else "waiting")
            return True
        with use_routes(document_routes(doc.pk)):
            if register_only:
                result, drawings = {**record.result, "registry": registry(record, doc, policy)}, None
                if result["registry"].get("error"):
                    result["warnings"] = [*result.get("warnings", []), UNMATCHED]
            else:
                result, drawings = analyze(record, doc, policy)
        _publish(record, doc, policy, result, drawings)
    except Exception:
        log.exception("Reference archive analysis failed for document %s", record.document_id)
        active.filter(status__in=RUNNING).update(status="ready" if register_only else "failed", updated_at=timezone.now())
    return True


def drain():
    try:
        while run_next():
            close_old_connections()
    except Exception:
        log.exception("Reference archive queue interrupted")
    finally:
        close_old_connections()
