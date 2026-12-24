"""A durable optional lane for classifying already published reference documents."""
from collections import defaultdict
import hashlib
from itertools import islice
import json
import logging
import re
import uuid

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .models import (ArchiveNoteSource, ArchivePolicy, ArchiveProject, ArchiveProjectChange,
                     ArchiveProjectSource, ArchiveRecord, Document, DrawingSheet, KnowledgeBase, TrackerItem)
from .publication import digest
from . import register_text
from .register_text import distinct, stored_fields

log = logging.getLogger(__name__)
KINDS = {
    "manual": "手册", "drawing": "工程图纸", "inspection": "检验报告",
    "certificate": "材料证书", "photo": "照片", "spreadsheet": "电子表格",
    "mixed": "混合文档", "other": "其他文档",
}
NAME, CODE = 180, 80  # a project name, and the ID printed with it
NOTE, NOTES = 300, 60  # one note of what earlier documents taught, and how many the comparison reads
# Only name and code are fixed. Everything else a project knows is a labelled field the manager asks for
# (in the guidance) or the documents share; a manager may type any of it and the analysis fills the rest.
OWN_LABELS = {"name": "项目名", "code": "编号"}
CONFLICT = "项目编号有冲突，有新线索时会自动重新匹配。"
AMBIGUOUS = "发现多个项目编号或名称，系统将自动核对。"
UNMATCHED = "项目信息表对照未完成，请稍后重试。"
# A comparison in progress is told apart from a full analysis so a restart can send each back to its own queue.
CLAIM = {"pending": "running", "matching": "checking", "deep_pending": "deep_running"}
RUNNING = (*CLAIM.values(), "reading")
ACTIVE = (*CLAIM, *RUNNING)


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


def _readable_ids(docs):
    from .spreadsheet_rows import row_documents_q
    return docs.filter(kb__active_fields__isnull=True).exclude(row_documents_q()).order_by().values("pk")


def readable_projects(docs):
    """A project is a merged record. Every contributor must still be readable.

    Check both the current links and the durable sources. A file can be moved
    after its facts were merged, and a link need not have been analysed yet.
    """
    readable = _readable_ids(docs)
    absent = ArchiveProjectSource.objects.filter(project_id=OuterRef("pk")).exclude(document_id__in=readable)
    hidden = ArchiveRecord.objects.filter(projects=OuterRef("pk")).exclude(document_id__in=readable)
    return ArchiveProject.objects.filter(~Exists(absent), ~Exists(hidden))


def visible_projects(kb, docs):
    return readable_projects(docs).filter(kb=kb)


def projects_for_reader(kb, allowed, libraries=None):
    """Apply the same library restrictions to lookups and subsequent evidence validation."""
    libraries = KnowledgeBase.objects.all() if libraries is None else libraries
    scope = libraries.filter(parent=kb) if kb.is_folder else libraries.filter(pk=kb.pk)
    ids = [lib.pk for lib in scope.select_related("parent") if allowed(lib)]
    return visible_projects(kb, documents(kb, libraries.filter(pk__in=ids)))


def complete_register(kb, projects):
    """Learned notes and comparison text may refer to any project."""
    return not ArchiveProject.objects.filter(kb=kb).exclude(pk__in=projects.values("pk")).exists()


def notes_visible(policy, docs, complete):
    """Notes can refer to both the current register and sources from previous registers."""
    return complete and (not policy or not policy.notes or
                         not policy.note_sources.exclude(document_id__in=_readable_ids(docs)).exists())


def comparison_documents(doc):
    from .access import kb_q
    kb = root(doc)
    viewer = doc.uploaded_by or kb.created_by
    return documents(kb, KnowledgeBase.objects.filter(kb_q(viewer)))


def comparison_projects(doc):
    return visible_projects(root(doc), comparison_documents(doc))


def project_for(kb, name, code=""):
    name = " ".join(name.split())
    if not name or len(name) > NAME:
        raise ValueError("请填写不超过 180 字的项目名称。")
    key = (code or name).casefold()
    if len(key) > 180:
        raise ValueError("项目名称过长。")
    rows = ArchiveProject.objects.filter(kb=kb)
    if code:
        from .archive_matching import same_code
        matches = [row for row in rows if same_code(row.code, code)][:2]
        if len(matches) > 1:
            raise ValueError("项目编号重复，请先核对项目信息表。")
        if matches:
            return matches[0]
        # Legacy rows used their first printed ID as the immutable key. An
        # edited code must never let that obsolete key match a different ID.
        legacy = rows.filter(key=key, code="").first()
        if legacy:
            return legacy
        key = "code:" + key
    row, _ = rows.get_or_create(kb=kb, key=key, defaults={"name": name, "code": code})
    if code and not same_code(row.code, code):
        raise ValueError("项目编号已更改，请核对项目信息表。")
    return row


def project_hints(kb, docs, project_ids):
    """Only use confirmed links visible to this viewer. Never persist inferred cross-document links."""
    records = ArchiveRecord.objects.filter(document__in=docs, status="ready").prefetch_related("projects")
    linked = defaultdict(set)
    unfiled = []
    for item in records.only("result", "project_locked"):
        hint = item.result.get("suggestion", {})
        projects = {p for p in item.projects.all() if p.pk in project_ids}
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


def queue(docs, *, deep=False):
    """Invalidate outstanding work without changing original documents or upload groups."""
    total = 0
    with transaction.atomic():
        ids = docs.order_by("pk").values_list("pk", flat=True).iterator(chunk_size=300)
        while batch := list(islice(ids, 300)):
            ArchiveRecord.objects.bulk_create([ArchiveRecord(document_id=pk) for pk in batch],
                                              ignore_conflicts=True)
            total += ArchiveRecord.objects.filter(document_id__in=batch).update(
                attempt=uuid.uuid4(), status="deep_pending" if deep else "pending", updated_at=timezone.now())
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


def _register_records(kb):
    # Disabled documents retain their readings and may be re-enabled after a reset.
    return ArchiveRecord.objects.filter(Q(document__kb=kb) | Q(document__kb__parent=kb))


def can_reset_register(kb, user):
    """A reset affects even unfiled records and sources that have since been moved."""
    from .access import can_manage_kb, managed_q
    if not can_manage_kb(user, kb):
        return False
    writable = Document.objects.filter(kb__in=KnowledgeBase.objects.filter(managed_q(user)))
    return not (_register_records(kb).exclude(document__in=writable).exists()
                or ArchiveRecord.objects.filter(projects__kb=kb).exclude(document__in=writable).exists()
                or ArchiveProjectSource.objects.filter(project__kb=kb).exclude(document_id__in=writable).exists())


def _retain_note_sources(policy):
    if not policy.notes:
        return
    sources = ArchiveProjectSource.objects.filter(project__kb=policy.kb)
    links = ArchiveRecord.objects.filter(projects__kb=policy.kb)
    ids = sources.values_list("document_id", flat=True).union(links.values_list("document_id", flat=True))
    pending = ids.iterator(chunk_size=500)
    while batch := list(islice(pending, 500)):
        ArchiveNoteSource.objects.bulk_create(
            [ArchiveNoteSource(policy=policy, document_id=pk) for pk in batch], ignore_conflicts=True)


def _without_comparison(result):
    result = dict(result) if isinstance(result, dict) else {}
    result.pop("registry", None)
    if "warnings" in result:
        result["warnings"] = [w for w in result["warnings"] if w not in (CONFLICT, AMBIGUOUS, UNMATCHED)]
    return result


@transaction.atomic
def reset_register(kb, user):
    """Serialize against publication. Keep the underlying readings, including work in flight."""
    policy = ArchivePolicy.objects.select_for_update().get(kb=kb)
    if not policy.registry or not can_reset_register(kb, user):
        raise PermissionDenied
    rows = ArchiveProject.objects.filter(kb=kb)
    count = rows.count()
    cleared = ArchiveRecord.objects.filter(projects__kb=kb).distinct().count()
    _retain_note_sources(policy)
    rows.delete()
    scope = _register_records(kb)
    now = timezone.now()
    scope.filter(status__in=("matching", "checking")).update(status="ready", attempt=uuid.uuid4())
    scope.filter(status="pending", result__has_key="kind").update(status="ready", attempt=uuid.uuid4())
    scope.filter(status="pending").update(status="waiting", attempt=uuid.uuid4())
    scope.filter(status="running").update(status="reading")
    scope.update(project_locked=False, tracker_state=None, tracker_data=None, updated_at=now)
    records = scope.filter(result__has_key="registry").only("pk", "result").order_by("pk").iterator(chunk_size=200)
    while batch := list(islice(records, 200)):
        for record in batch:
            record.result = _without_comparison(record.result)
        ArchiveRecord.objects.bulk_update(batch, ["result"])
    return count, cleared


def queue_incremental(docs, policy):
    """Read new/changed documents. Compare existing readings without rerunning classification."""
    full, compare = [], []
    for doc in docs.select_related("archive_record").defer("html_content").iterator(chunk_size=100):
        item = getattr(doc, "archive_record", None)
        if item and item.status in ACTIVE:
            continue
        if (not item or item.status != "ready" or item.source_digest != digest(doc.md_content)
                or item.result.get("pre_read") is False and policy.pre_read):
            full.append(doc.pk)
            continue
        decision = item.result.get("registry") or {}
        if (decision.get("error") or decision.get("pending_evidence") or
                decision.get("guidance") != digest(policy.instructions)):
            compare.append(doc.pk)
    return queue(docs.filter(pk__in=full)), queue_register(docs.filter(pk__in=compare))


def retry_related(project, *, exclude=None, signals=()):
    """Revisit type filings only on relevant changes, including legacy unresolved records."""
    from .archive_matching import CONTRACT, code_difference, code_key, names, normalized, same_code
    keys = names(project) | {normalized(project.code)}
    keys.discard("")
    contracts = {code_key(v) for k, value in project.fields.items() if CONTRACT.search(k)
                 for v in (value if isinstance(value, list) else [value]) if v}
    # Shared upload folders can contain hundreds of unrelated projects.
    changed = {s for s in signals if not s.startswith("📁 ")}
    waiting = ArchiveRecord.objects.filter(
        Q(result__registry__has_key="filed_by_kind") | Q(result__registry__pending_evidence=True),
        status="ready", project_locked=False,
        document__in=documents(project.kb, KnowledgeBase.objects.all())).exclude(pk=exclude)
    ids = []
    for record in waiting.only("result").iterator(chunk_size=200):
        decision = record.result["registry"]
        facts = decision.get("facts", {})
        suggestion = record.result.get("suggestion") or {}
        watch_names = [*decision.get("link_names", []), facts.get("name"), suggestion.get("project_name")]
        watch_codes = [*decision.get("link_codes", []), facts.get("code"), suggestion.get("code"),
                       *suggestion.get("codes", [])]
        watch_contracts = {code_key(v) for k, value in facts.get("fields", {}).items() if CONTRACT.search(k)
                           for v in (value if isinstance(value, list) else [value])}
        watch_contracts.update(decision.get("contract_keys", []))
        if (decision.get("candidate") == project.pk or contracts & watch_contracts
                or any(normalized(n) in keys for n in watch_names)
                or any(same_code(c, project.code) or code_difference(c, project.code) == "glyph" for c in watch_codes)
                or changed.intersection(record.result.get("signals", []))):
            ids.append(record.pk)
    if ids:
        waiting.filter(pk__in=ids).update(status="matching", attempt=uuid.uuid4(), updated_at=timezone.now())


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
                kb=kb, key=f"record:{item_id}", defaults={"name": name[:NAME]})
            ArchiveRecord.objects.bulk_create([ArchiveRecord(document_id=pk, status="waiting") for pk in ids],
                                              ignore_conflicts=True)
            # Membership chosen by hand: the comparison adds what a document says, but never moves it.
            for record in ArchiveRecord.objects.filter(document_id__in=ids, project_locked=False):
                record.projects.set([row])
                ArchiveProjectSource.objects.get_or_create(project=row, document_id=record.document_id)
                record.project_locked = True
                record.save(update_fields=["project_locked", "updated_at"])
                filed += 1
            opened += created
    return opened, filed


ROW_NUMBER = re.compile(r"(?i)行\s*\d+|第\s*\d+\s*行|(?<![a-z])rows?\s*\d+")


def usable_notes(value):
    """What a comparison learned about recognising projects, without a note that points at a register row by
    number: rows are added, merged and moved, a project name stays."""
    return [note for note in distinct(value, size=NOTE, cap=3) if not ROW_NUMBER.search(note)]


def clean_facts(value):
    """Only short strings and labelled values the model may have written; whatever else is dropped."""
    value = value if isinstance(value, dict) else {}
    facts = {"name": value.get("name") if isinstance(value.get("name"), str) else "",
             "code": value.get("code") if isinstance(value.get("code"), str) else "",
             "fields": stored_fields(value.get("fields"))}
    # A name is a few words: a reply that ran on into a description keeps its first clause.
    facts["name"] = re.split(r"[;；.。\n]", facts["name"])[0].strip()[:80]
    facts["code"] = " ".join(facts["code"].split())[:CODE]
    return facts


def shown(value):
    """One field as a page shows it: several values side by side."""
    return "；".join(value) if isinstance(value, list) else (value or "")


def shown_fields(project):
    """The fields of a project as (label, text) pairs, in the order they were added."""
    return [(label, shown(value)) for label, value in (project.fields if isinstance(project.fields, dict) else {}).items()]


def lock_labels(project):
    """The fields the manager explicitly protected against automatic updates."""
    return [OWN_LABELS.get(key, key) for key in (project.locked if isinstance(project.locked, list) else [])]


def project_info(project):
    """What a lookup may read. A project that only has its name contributes nothing."""
    info = {"code": project.code} if project.code else {}
    info.update({label: shown(value) for label, value in (project.fields if isinstance(project.fields, dict) else {}).items() if value})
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


def _merge(row, additions, corrections, names=()):
    """Merge additions and legacy scalar corrections while respecting per-field locks."""
    locked = set(row.locked) if isinstance(row.locked, list) else set()
    fields = dict(row.fields) if isinstance(row.fields, dict) else {}
    for changes, correcting in ((corrections, True), (additions, False)):
        for label, value in changes.items():
            if label in locked:
                continue
            current = fields.get(label)
            if current is not None and (isinstance(value, list) or isinstance(current, list)):
                # Another spelling of a value the list holds is not one more value.
                fields[label] = register_text.append_values(label, current, value)
            elif current is None or correcting:
                fields[label] = value
            elif label not in corrections:
                fields[label] = register_text.extend_period(label, current, value)
    row.fields = fields
    # Every name a document used for this project helps the next comparison recognise it.
    row.aliases = [name for name in distinct(row.aliases, names, size=120, cap=30)
                   if name.casefold() != row.name.casefold()]


def notes_digest(notes):
    """The notes a comparison read. A reply that names a position may only drop notes it was actually shown."""
    return hashlib.sha1(json.dumps(notes, ensure_ascii=False).encode("utf-8")).hexdigest()


def _remember(policy, decision):
    """Keep what the comparison learned about recognising projects; drop the notes this document proved wrong.
    The notes are read again here: a manager may have rewritten them since the comparison read them."""
    current = ArchivePolicy.objects.select_for_update().filter(pk=policy.pk).first()
    if current is None:
        return
    notes = [note for note in (current.notes if isinstance(current.notes, list) else []) if isinstance(note, str)]
    shown = decision.get("notes_digest") == notes_digest(notes)
    wrong = {index for index in (decision.get("forget") if shown and isinstance(decision.get("forget"), list) else [])
             if type(index) is int and 0 <= index < len(notes)}
    known = {note.casefold() for note in notes}
    learned = [note for note in distinct(decision.get("remember"), size=NOTE, cap=3) if note.casefold() not in known]
    notes = [note for index, note in enumerate(notes) if index not in wrong]
    current.notes = (notes + learned)[-NOTES:]
    current.save(update_fields=["notes"])


def _update_project(target, item, additions, corrections, name, edit, code=""):
    """Apply the explicit operations from a single matched project, preserving later edits and locks."""
    before = target.fields
    locked = set(target.locked or [])
    if not edit or edit["id"] != target.pk:
        edit = {}
    original = edit.get("before", {})
    unchanged = {k for k, v in original.items() if k not in locked and before.get(k) == v}
    # Legacy comparisons used "correct" for scalar changes and list additions.
    corrections = {k: v for k, v in corrections.items() if k not in before or k in unchanged}
    names = [name]
    changes = []
    if code and not target.code and "code" not in locked:
        changes.append({"field": "编号", "before": "", "after": code})
        target.code = code
    renamed = edit.get("rename")
    if (renamed and "name" not in locked and target.name == edit["name"] and renamed != target.name
            and not ArchiveProject.objects.filter(kb=target.kb, name__iexact=renamed).exclude(pk=target.pk).exists()):
        names.append(target.name)
        changes.append({"field": "项目名", "before": target.name, "after": renamed})
        if not target.key.startswith(("record:", "code:")):
            target.key = f"project:{target.pk}"
        target.name = renamed
    _merge(target, additions, corrections, names=names)
    fields = target.fields
    for label, value in edit.get("replace", {}).items():
        if label in unchanged:
            fields[label] = value
    for label, values in edit.get("remove", {}).items():
        if label not in unchanged or not isinstance(fields.get(label), list):
            continue
        discard = {s.casefold() for s in (values if isinstance(values, list) else [values])}
        kept = [s for s in fields[label] if s.casefold() not in discard]
        if kept:
            fields[label] = kept
        else:
            fields.pop(label)
    deleted = edit.get("delete")
    if isinstance(deleted, str):
        deleted = [deleted]
    for label in deleted if isinstance(deleted, list) else ():
        if isinstance(label, str) and label in unchanged:
            fields.pop(label, None)
    target.save()
    ArchiveProjectSource.objects.get_or_create(project=target, document_id=item.document_id)
    for label in dict.fromkeys([*before, *fields]):
        if before.get(label) != fields.get(label):
            changes.append({"field": label, "before": shown(before.get(label)), "after": shown(fields.get(label))})
    if changes:
        ArchiveProjectChange.objects.create(project=target, document_id=item.document_id, changes=changes)


def _file_in_register(policy, item, result):
    """Reconcile the proposal with current identities before any project or note changes."""
    decision = result.get("registry") or {}
    edit = decision.pop("_edit", None)
    snapshot = decision.pop("_ocr_evidence", None)
    if decision.get("error"):
        return None
    facts = clean_facts(decision.get("facts"))
    suggestion = result.get("suggestion") or {}
    if decision.get("pending_evidence"):
        if decision.get("conflict"):
            result["warnings"].append(CONFLICT)
        return None
    if suggestion.get("ambiguous") and not (decision.get("link_only") or decision.get("verified_new")):
        result["warnings"].append(AMBIGUOUS)
        decision.update(match=None, candidate=None, project=None, pending_evidence=True)
        return None
    code = suggestion.get("code") or facts["code"]
    printed = code.casefold()
    additions = decision.get("row") if isinstance(decision.get("row"), dict) else {}
    corrections = decision.get("correct") if isinstance(decision.get("correct"), dict) else {}
    from .archive_matching import same_code, still_supported
    # Only lock rows that can participate in this decision. The search over
    # the register ran outside the write transaction.
    linked_ids = list(item.projects.values_list("pk", flat=True)) if item.project_locked else []
    lookup = Q(pk__in=linked_ids) | Q(pk=decision.get("match"))
    if printed:
        lookup |= Q(code__iexact=code) | Q(code="", key=printed)
    rows = {p.pk: p for p in ArchiveProject.objects.filter(lookup, kb=policy.kb).select_for_update()}
    if printed:
        # An ID is matched apart from its marks, which the database cannot do: every coded row is read here.
        rows.update({p.pk: p for p in ArchiveProject.objects.filter(kb=policy.kb).exclude(code="").select_for_update()
                     if p.pk not in rows and same_code(p.code, code)})

    def conflict(candidate=None):
        result["warnings"].append(CONFLICT)
        decision.update(match=None, candidate=candidate.pk if candidate else None, project=None, pending_evidence=True)

    matches = [row for row in rows.values() if printed and (same_code(row.code, code)
               or not row.code and row.key == printed)]
    if len(matches) > 1:
        return conflict()
    by_code = matches[0] if matches else None
    ocr = decision.get("ocr_match")
    if ocr:
        # Recheck the compared row under lock. An exact row may have arrived or
        # a manager may have changed the ID while the model was running.
        selected = rows.get(decision.get("match"))
        if (not selected or selected.pk != ocr["id"] or selected.code != ocr["code"]
                or not snapshot or not still_supported(selected, snapshot)
                or by_code and by_code != selected):
            decision.pop("ocr_match", None)
            return conflict(selected)
        code = selected.code
    elif facts["code"] and not same_code(facts["code"], code):
        return conflict()
    joined = dict(facts["fields"])
    for label, value in additions.items():
        current = joined.get(label)
        joined_values = (register_text.append_values(label, current, value)
                         if current is not None and (isinstance(value, list) or isinstance(current, list)) else value)
        joined[label] = joined_values
    if item.project_locked:
        linked = [rows[pk] for pk in linked_ids if pk in rows]
        # Never guess which of several manually linked rows should receive a fact.
        chosen = linked[0] if len(linked) == 1 else None
        if chosen is not None:
            if ((printed and chosen.code and not same_code(chosen.code, code))
                    or not comparison_projects(item.document).filter(pk=chosen.pk).exists()):
                return conflict()
            if decision.get("match") == chosen.pk:
                _update_project(chosen, item, joined, corrections, facts["name"], edit)
            else:
                _update_project(chosen, item, facts["fields"], {}, facts["name"], None)
        return None
    pick = decision.get("match")
    target = rows.get(pick)
    if decision.get("candidate") is not None:
        decision["pending_evidence"] = True
        return None
    if pick is not None and target is None:
        return conflict()
    if target and printed and ((target.code and not same_code(target.code, code))
                               or (by_code and by_code != target)):
        return conflict(target)
    if target is None and by_code:
        target = by_code
        # A proposed new row cannot correct an existing one it did not identify.
        corrections = {}
    # Retain an uncertain OCR observation for retrieval, never promote it to
    # a register number (including on a new or previously unnumbered row).
    if decision.get("unreadable_code"):
        if any(same_code(facts["name"], c) for c in (code, suggestion.get("code"), facts["code"])):
            facts["name"] = ""
        code = ""
    if target is None and (facts["name"] or code):
        target = project_for(policy.kb, decision.get("separate_name") or facts["name"] or code, code)
    if target is None:
        decision.update(project=None, pending_evidence=True)
        return None
    if not comparison_projects(item.document).filter(pk=target.pk).exists():
        return conflict()
    from .archive_matching import different_scope
    if different_scope(target, facts):
        return conflict(target)
    if decision.get("link_only"):
        decision["project"] = target.pk
        return target
    previous = (target.name, target.code, target.aliases, target.fields)
    _update_project(target, item, joined, corrections, facts["name"], edit, code)
    _remember(policy, decision)
    decision["project"] = target.pk
    if target.pk not in rows or previous != (target.name, target.code, target.aliases, target.fields):
        retry_related(target, exclude=item.pk, signals=result.get("signals", ()))
    return target


def _link_printed(item, result):
    """Resolve every identity under the current permissions without copying facts across projects."""
    from .archive_matching import names, normalized, same_code
    decision = result["registry"]
    by_name = "link_names" in decision
    wanted = {normalized(n) for n in decision["link_names"]} if by_name else set(decision["link_codes"])
    found = defaultdict(list)
    for project in comparison_projects(item.document).select_for_update():
        identities = wanted & names(project) if by_name else {text for text in wanted if same_code(project.code, text)}
        for identity in identities:
            found[identity].append(project)
    if any(len(found[identity]) != 1 for identity in wanted):
        decision["pending_evidence"] = True
        return []
    rows = list(dict.fromkeys(matches[0] for matches in found.values()))
    decision["projects"] = [p.pk for p in rows]
    if len(rows) == 1:
        decision["project"] = rows[0].pk
    return rows


def _publish(record, doc, policy, result, drawings=None):
    with transaction.atomic():
        # Same lock order as settings/reset. A completed comparison must not race a reset.
        current_policy = ArchivePolicy.objects.select_for_update().filter(pk=policy.pk).first()
        current = Document.objects.select_for_update().filter(pk=doc.pk, status="completed").first()
        if current is None:
            ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt, status__in=RUNNING).update(status="waiting")
            return
        item = ArchiveRecord.objects.select_for_update().filter(
            pk=record.pk, attempt=record.attempt, status__in=RUNNING).first()
        if not item:
            return
        if (current.md_content != doc.md_content or current.file.name != doc.file.name
                or current.kb_id != doc.kb_id or not current_policy or not current_policy.enabled
                or any(getattr(current_policy, field) != getattr(policy, field)
                       for field in ("kb_id", "pre_read", "suggest", "auto_file", "instructions", "registry"))):
            item.status = "waiting"
            item.save(update_fields=["status", "updated_at"])
            return
        deep = item.status == "deep_running"
        reading_only = item.status == "reading" or deep
        filed_now = item.status == "running"
        if reading_only:
            result = _without_comparison(result)
            if deep and item.source_digest == digest(doc.md_content) and "registry" in item.result:
                result["registry"] = item.result["registry"]
                if result["registry"].get("filed_by_kind"):
                    result["registry"]["filed_by_kind"] = result["kind"]
        item.kind = result["kind"]
        previous = set(item.projects.values_list("pk", flat=True)) if policy.registry else set()
        compared = not reading_only and policy.registry and policy.suggest and result.get("registry")
        # A comparison that did not finish teaches nothing: the filing stays as it was.
        undecided = bool(compared and result["registry"].get("error"))
        filed = None
        links = None
        if drawings is not None:
            result["pre_read"] = deep or policy.pre_read
            if deep:
                # What was read in detail belongs to this content: filing it again keeps that and never reads twice.
                result["deep"] = digest(doc.md_content)
        if compared and not undecided:
            compared["guidance"] = digest(policy.instructions)
            contracts = compared.pop("_contract_keys", [])
            if compared.get("link_codes") or compared.get("link_names"):
                compared.pop("_edit", None)
                compared.pop("_ocr_evidence", None)
                if not item.project_locked:
                    links = _link_printed(item, result)
            else:
                filed = _file_in_register(policy, item, result)
            if not item.project_locked and not filed and not links and compared.pop("pending_evidence", False):
                # Final, searchable filing by type. Only a relevant register
                # change reopens it, never every incremental import.
                compared["filed_by_kind"] = item.kind
                if contracts:
                    compared["contract_keys"] = contracts
                result["warnings"] = [w for w in result["warnings"] if w not in (AMBIGUOUS, CONFLICT)]
        item.source_digest = digest(doc.md_content)
        item.result = result
        item.status = "ready"
        suggestion = result.get("suggestion", {})
        if not reading_only and not item.project_locked and not undecided:
            if links is not None:
                item.projects.set(links)
            elif filed is not None:
                item.projects.set([filed])
            elif not compared and policy.auto_file and policy.suggest and suggestion.get("exact") and not result["warnings"]:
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
        if policy.registry:
            from .archive_tracker import sync
            sync(policy.kb, previous.union(item.projects.values_list("pk", flat=True)))
        if (filed_now and current_policy.registry and current_policy.auto_deep
                and result.get("deep") != digest(doc.md_content)):
            # The library reads every page in detail once a document is filed. The reading takes its turn
            # behind the filings of the other documents, and leaves the filing as it is.
            ArchiveRecord.objects.filter(pk=item.pk).update(
                status="deep_pending", attempt=uuid.uuid4(), updated_at=timezone.now())


def recover():
    """Called when the worker starts: nothing it stopped can still be running."""
    ArchiveRecord.objects.filter(status="reading").update(status="waiting")
    for queued, running in CLAIM.items():
        ArchiveRecord.objects.filter(status=running).update(status=queued)
    from . import archive_tracker
    archive_tracker.recover()


def run_next():
    pending = ArchiveRecord.objects.filter(status__in=tuple(CLAIM), document__status="completed")
    record = pending.select_related("document__kb__parent").order_by("updated_at", "document__created_at", "pk").first()
    if not record:
        from . import archive_tracker
        return archive_tracker.run_next()
    active = ArchiveRecord.objects.filter(pk=record.pk, attempt=record.attempt)
    register_only = record.status == "matching"
    if not active.filter(status=record.status).update(status=CLAIM[record.status], updated_at=timezone.now()):
        return True
    try:
        from .archive_reader import analyze, registry
        from .personal_services import document_routes, use_routes
        doc = record.document
        kb = root(doc)
        policy = ArchivePolicy.objects.filter(kb=kb, enabled=True).first()
        if not policy or not supported(kb) or register_only and not (policy.registry and policy.suggest):
            active.update(status="ready" if register_only else "waiting")
            return True
        with use_routes(document_routes(doc.pk)):
            if register_only:
                if record.source_digest != digest(doc.md_content):
                    active.update(status="waiting")
                    return True
                result, drawings = _without_comparison(record.result), None
                result.setdefault("warnings", [])
                result["registry"] = registry(record, doc, policy, result=result)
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
