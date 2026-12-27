"""Persist and authorize external material used when new tracker records are registered."""
import json
from uuid import UUID

from django.db import transaction
from django.db.models import Q

from . import access
from .models import DEPARTMENT_GENERAL, Document, KbTracker, KnowledgeBase, TrackerReferenceLink
from .tracker_sheets import permitted_docs

MAX_SOURCES = 16
MAX_NOTE = 500
UNAVAILABLE = "参考来源已不可用或其可见范围比结果库更小，请调整登记参考设置。"
STALE = "登记参考设置已更改，请重新运行。"


def ids(raw, key, limit):
    values = raw.get(key, [])
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError("所选参考来源过多。")
    try:
        if any(not isinstance(v, str) for v in values):
            raise ValueError
        return list(dict.fromkeys(str(UUID(v)) for v in values))
    except (TypeError, ValueError):
        raise ValueError("参考来源编号无效。") from None


def normalize(raw, *, require_fields=False):
    if not isinstance(raw, dict) or type(raw.get("pdf_images", False)) is not bool:
        raise ValueError("登记参考设置无效。")
    instruction = raw.get("instruction", "")
    if not isinstance(instruction, str) or len(instruction) > 1000:
        raise ValueError("参考规则最多 1000 个字符。")
    pdf_fields = raw.get("pdf_fields", [])
    if not isinstance(pdf_fields, list) or any(
            not isinstance(label, str) or not label.strip() or len(label) > 200 for label in pdf_fields):
        raise ValueError("请选择需核对 PDF 原页的追踪字段。")
    pdf_fields = list(dict.fromkeys(label.strip() for label in pdf_fields)) if raw.get("pdf_images") else []
    docs, tables = ids(raw, "documents", MAX_SOURCES), ids(raw, "trackers", MAX_SOURCES)
    libraries = ids(raw, "libraries", MAX_SOURCES)
    if len(docs) + len(tables) + len(libraries) > MAX_SOURCES:
        raise ValueError(f"每张追踪表最多可添加 {MAX_SOURCES} 项参考资料。")
    direct = ids(raw, "direct_documents", MAX_SOURCES)
    table_docs = ids(raw, "table_documents", MAX_SOURCES)
    if not (set(direct) | set(table_docs)) <= set(docs) or set(direct) & set(table_docs):
        raise ValueError("请为每份已选文档选择一种参考方式。")
    modes = raw.get("library_modes", {})
    if not isinstance(modes, dict) or any(k not in libraries or v not in ("auto","tables","text") for k,v in modes.items()):
        raise ValueError("整库文档的查阅方式无效。")
    modes = {k:v for k,v in modes.items() if v != "auto"}
    handles = {f"{kind}:{key}" for kind, keys in (("document", docs), ("tracker", tables), ("library", libraries))
               for key in keys}
    optional = raw.get("optional_sources", [])
    if not isinstance(optional,list) or len(optional)>len(handles) or any(not isinstance(k,str) or k not in handles for k in optional):
        raise ValueError("按需使用的来源必须已经选入。")
    optional = list(dict.fromkeys(k for k in optional if k not in {f"document:{v}" for v in direct}))
    notes = raw.get("source_notes", {})
    if not isinstance(notes, dict) or any(k not in handles or not isinstance(v, str) or len(v) > MAX_NOTE
                                           for k, v in notes.items()):
        raise ValueError("每个已选来源的用途最多 500 个字符。")
    notes = {k:v.strip() for k,v in notes.items() if v.strip()}
    # Editor submissions distinguish an explicit auto choice from an unfinished field.
    # Persist the compact representation so older settings and background jobs keep working.
    if require_fields:
        if notes.keys() != handles:
            raise ValueError("请填写每项参考资料的用途。")
        auto = set(ids(raw, "auto_documents", MAX_SOURCES))
        chosen = set(direct) | set(table_docs)
        if auto & chosen or auto | chosen != set(docs) or set(raw.get("library_modes", {})) != set(libraries):
            raise ValueError("请为每项参考资料选择查阅方式。")
    if not (handles or raw.get("pdf_images")):
        return {}
    return {"documents": docs, "trackers": tables, "pdf_images": raw.get("pdf_images", False),
            **({"pdf_fields":pdf_fields} if pdf_fields else {}),
            "instruction": instruction.strip(), **({"libraries": libraries} if libraries else {}),
            **({"direct_documents": direct} if direct else {}),
            **({"table_documents": table_docs} if table_docs else {}),
            **({"optional_sources": optional} if optional else {}),
            **({"library_modes": modes} if modes else {}), **({"source_notes": notes} if notes else {})}


def from_form(post):
    try:
        return normalize(json.loads(post.get("tracker_references") or "{}"), require_fields=True)
    except (TypeError, json.JSONDecodeError):
        raise ValueError("登记参考设置无效。") from None


def grants(kb):
    return {kb.department, *kb.shared_department_names}


def restrictions(kb):
    root = access.root_kb(kb)
    groups = [grants(root)]
    if root.pk != kb.pk and kb.department != root.department:
        groups.append(grants(kb))
    return [group for group in groups if DEPARTMENT_GENERAL not in group]


def compatible(user, target, source):
    if not access.kb_accessible(user, source):
        return False
    dest, origin = access.root_kb(target), access.root_kb(source)
    if dest.pk == origin.pk:
        return False
    if dest.visibility == "individual" or target.visibility == "individual":
        owner = dest.created_by if dest.visibility == "individual" else target.created_by
        return access.kb_accessible(owner, source)
    if origin.visibility == "individual" or source.visibility == "individual":
        return False
    dest_groups = restrictions(target)
    return all(any(group <= needed for group in dest_groups) for needed in restrictions(source))


def source_libraries(user, target, root):
    """Only rows whose every originating document can be shared with the destination."""
    scope = KnowledgeBase.objects.filter(access.kb_q(user)).filter(Q(pk=root.pk) | Q(parent_id=root.pk))
    dest = access.root_kb(target)
    if dest.visibility == "individual" or target.visibility == "individual":
        owner = dest.created_by if dest.visibility == "individual" else target.created_by
        return scope.filter(access.kb_q(owner))
    eligible = Q(pk=root.pk) | Q(department=root.department) | Q(department=DEPARTMENT_GENERAL)
    eligible |= Q(shared_departments__name=DEPARTMENT_GENERAL)
    for group in restrictions(target):
        covering = KnowledgeBase.objects.all()
        for department in group:
            covering = covering.filter(Q(department=department) | Q(shared_departments__name=department))
        eligible |= Q(pk__in=covering.values("pk"))
    return scope.filter(eligible, visibility="shared").distinct()


def resolve(user, target, config):
    if not access.can_manage_kb(user, target):
        raise ValueError("登记参考设置的管理权限已失效，请由当前管理员重新保存。")
    docs = permitted_docs(Document.objects.filter(access.kb_q(user, "kb__"))).select_related(
        "kb__parent", "kb__created_by", "kb__parent__created_by").defer("md_content", "html_content").in_bulk(config["documents"])
    tables = KbTracker.objects.filter(enabled=True, kb__parent__isnull=True, kb_id__in=config["trackers"]).select_related("kb")
    docs = {str(doc.pk): doc for doc in docs.values()}
    tables = {str(table.kb_id): table for table in tables}
    ids = config.get("libraries", [])
    libraries = {str(k.pk): k for k in access.accessible_kbs(user).filter(pk__in=ids).select_related("created_by")}
    if set(libraries) != set(ids) or set(docs) != set(config["documents"]) or set(tables) != set(config["trackers"]):
        raise ValueError(UNAVAILABLE)
    if any(not compatible(user, target, item.kb) for item in (*docs.values(), *tables.values())):
        raise ValueError(UNAVAILABLE)
    if any(not compatible(user, target, library) for library in libraries.values()):
        raise ValueError(UNAVAILABLE)
    return ([docs[key] for key in config["documents"]], [tables[key] for key in config["trackers"]],
            [libraries[key] for key in ids])


@transaction.atomic
def save(tracker, user, raw, *, version=None, require_fields=False):
    config = normalize(raw, require_fields=require_fields)
    live = KbTracker.objects.select_for_update().get(pk=tracker.pk)
    if not access.can_manage_kb(user, live.kb):
        raise ValueError("没有管理此追踪表的权限。")
    if version is not None and version != live.reference_version:
        raise ValueError(STALE)
    docs, tables, libraries = resolve(user, live.kb, config) if config else ([], [], [])
    if any(str(d.pk) in config.get("direct_documents", []) and d.is_spreadsheet for d in docs):
        raise ValueError("电子表格请按需查询，不能直接带入全文。")
    if Document.objects.filter(pk__in=config.get("direct_documents", []), md_content="").exists():
        raise ValueError("这份文档还没有可直接带入的正文。")
    if config == live.reference_config and (not config or live.reference_user_id == user.pk):
        return live
    live.reference_config, live.reference_user = config, user if config else None
    live.reference_version += 1
    live.schema_version += 1
    live.save(update_fields=["reference_config","reference_user","reference_version","schema_version","updated_at"])
    roots = {kb.pk for kb in libraries} | {access.root_kb(x.kb).pk for x in [*docs, *tables]}
    live.reference_links.exclude(library_id__in=roots).delete()
    TrackerReferenceLink.objects.bulk_create([TrackerReferenceLink(tracker=live, library_id=pk) for pk in roots],
                                             ignore_conflicts=True)
    return live


def assert_current(tracker, *, lock=False, include_sources=False):
    qs = KbTracker.objects.select_for_update(of=("self",)) if lock else KbTracker.objects.all()
    live = qs.select_related("reference_user", "kb__parent").get(pk=tracker.pk)
    if not live.enabled or live.reference_version != tracker.reference_version:
        raise ValueError(STALE)
    sources = resolve(live.reference_user, live.kb, live.reference_config) if live.reference_config else ([],[],[])
    return (live,sources) if include_sources else live


def replace_document(old, replacement):
    """A reference to a synced file follows the same remote item across published revisions."""
    root = access.root_kb(old.kb)
    for tracker in KbTracker.objects.select_for_update(of=("self",)).filter(reference_links__library=root).order_by("pk"):
        ids = tracker.reference_config.get("documents", [])
        if str(old.pk) in ids:
            raw = dict(tracker.reference_config)
            for key in ("documents", "direct_documents", "table_documents"):
                if key in raw:
                    raw[key] = list(dict.fromkeys(str(replacement.pk) if v == str(old.pk) else v for v in raw[key]))
            if replacement.is_spreadsheet and str(replacement.pk) in raw.get("direct_documents", ()):
                raw["direct_documents"].remove(str(replacement.pk))
                raw["table_documents"] = list(dict.fromkeys([*raw.get("table_documents", []), str(replacement.pk)]))
            if "optional_sources" in raw:
                raw["optional_sources"] = list(dict.fromkeys(f"document:{replacement.pk}" if key == f"document:{old.pk}" else key
                                                            for key in raw["optional_sources"]))
            notes = dict(raw.get("source_notes", {}))
            if old_note := notes.pop(f"document:{old.pk}", None):
                notes[f"document:{replacement.pk}"] = old_note
                raw["source_notes"] = notes
            tracker.reference_config = raw
            tracker.reference_version += 1
            tracker.save(update_fields=["reference_config", "reference_version", "updated_at"])
