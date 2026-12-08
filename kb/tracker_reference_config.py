"""Persist and authorize external material used when new tracker records are registered."""
import json
from uuid import UUID

from django.db import transaction
from django.db.models import Q

from . import access
from .models import DEPARTMENT_GENERAL, Document, KbTracker, KnowledgeBase, TrackerReferenceLink
from .tracker_sheets import permitted_docs

MAX_DOCS = 6
MAX_TABLES = 4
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


def normalize(raw):
    if not isinstance(raw, dict) or type(raw.get("pdf_images", False)) is not bool:
        raise ValueError("登记参考设置无效。")
    instruction = raw.get("instruction", "")
    if not isinstance(instruction, str) or len(instruction) > 1000:
        raise ValueError("参考规则最多 1000 个字符。")
    docs, tables = ids(raw, "documents", MAX_DOCS), ids(raw, "trackers", MAX_TABLES)
    if not (docs or tables or raw.get("pdf_images")):
        return {}
    return {"documents": docs, "trackers": tables, "pdf_images": raw.get("pdf_images", False),
            "instruction": instruction.strip()}


def from_form(post):
    try:
        return normalize(json.loads(post.get("tracker_references") or "{}"))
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
    if set(docs) != set(config["documents"]) or set(tables) != set(config["trackers"]):
        raise ValueError(UNAVAILABLE)
    if any(not compatible(user, target, item.kb) for item in (*docs.values(), *tables.values())):
        raise ValueError(UNAVAILABLE)
    return [docs[key] for key in config["documents"]], [tables[key] for key in config["trackers"]]


@transaction.atomic
def save(tracker, user, raw, *, version=None):
    config = normalize(raw)
    live = KbTracker.objects.select_for_update().get(pk=tracker.pk)
    if not access.can_manage_kb(user, live.kb):
        raise ValueError("没有管理此追踪表的权限。")
    if version is not None and version != live.reference_version:
        raise ValueError(STALE)
    docs, tables = resolve(user, live.kb, config) if config else ([], [])
    if config == live.reference_config and (not config or live.reference_user_id == user.pk):
        return live
    live.reference_config, live.reference_user = config, user if config else None
    live.reference_version += 1
    live.schema_version += 1
    live.save(update_fields=["reference_config","reference_user","reference_version","schema_version","updated_at"])
    roots = {access.root_kb(x.kb).pk for x in [*docs, *tables]}
    live.reference_links.exclude(library_id__in=roots).delete()
    TrackerReferenceLink.objects.bulk_create([TrackerReferenceLink(tracker=live, library_id=pk) for pk in roots],
                                             ignore_conflicts=True)
    return live


def assert_current(tracker, *, lock=False):
    qs = KbTracker.objects.select_for_update(of=("self",)) if lock else KbTracker.objects.all()
    live = qs.select_related("reference_user", "kb__parent").get(pk=tracker.pk)
    if not live.enabled or live.reference_version != tracker.reference_version:
        raise ValueError(STALE)
    if live.reference_config:
        resolve(live.reference_user, live.kb, live.reference_config)
    return live


def replace_document(old, replacement):
    """A reference to a synced file follows the same remote item across published revisions."""
    root = access.root_kb(old.kb)
    for tracker in KbTracker.objects.select_for_update(of=("self",)).filter(reference_links__library=root).order_by("pk"):
        ids = tracker.reference_config.get("documents", [])
        if str(old.pk) in ids:
            tracker.reference_config = {**tracker.reference_config, "documents":[
                str(replacement.pk) if key == str(old.pk) else key for key in ids]}
            tracker.reference_version += 1
            tracker.save(update_fields=["reference_config", "reference_version", "updated_at"])
