from __future__ import annotations

"""根据两库当前可见的元数据发现关联，建议须经人工确认才会成为边。"""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict

from django.db.models import Count, Q, UUIDField
from django.db.models.functions import Coalesce

from . import access
from .active_fields import field_selection_owner, visible_fields
from .models import KnowledgeAssertion, KnowledgeBase, KnowledgeBaseLink


Kind = KnowledgeBaseLink.Kind
INVERSE = {Kind.REFERENCES: "被引用", Kind.DEPENDS_ON: "被依赖", Kind.SUPPLEMENTS: "被补充"}


def matches_suggestion(proposal, kind, source_slug, target_slug):
    """Symmetric relationships can be confirmed in either reading order."""
    return (proposal["kind"] == kind and
            (kind not in INVERSE or (proposal["left"], proposal["right"]) == (source_slug, target_slug)))

_MODEL_CODE = re.compile(r"(?<![A-Z0-9_-])[A-Z][A-Z0-9]{0,11}(?:[-_][A-Z0-9]{1,12})+(?![A-Z0-9_-])", re.I | re.ASCII)
_KEY_FIELD = re.compile(r"(?:编号|编码|序列号|型号|图号|单号|合同号|资产号|设备号|料号|(?<![a-z0-9])(?:id|code|number|no\.?))$", re.I)


def public_description(kb: KnowledgeBase) -> str:
    """字段受限的库不通过图谱暴露自由文本摘要。"""
    return "" if kb.active_fields is not None and (kb.table_query or kb.category == "business") else kb.description


def _mention(source: KnowledgeBase, target: KnowledgeBase) -> str:
    """返回完整库名或 slug 周围的一段库说明，供审核者核对语境。"""
    text = " ".join(public_description(source).split())
    if not text:
        return ""
    for term in (target.name.strip(), target.slug):
        if len(term) < 3:
            continue
        before = r"(?<![a-z0-9_-])" if term[0].isascii() else ""
        after = r"(?![a-z0-9_-])" if term[-1].isascii() else ""
        match = re.search(before + re.escape(term) + after, text, flags=re.I)
        if match:
            start, end = max(0, match.start() - 36), min(len(text), match.end() + 48)
            return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return ""


def _identifiers(kb: KnowledgeBase, can_manage: bool) -> dict[str, str]:
    """仅接受有业务前缀的标识字段，忽略泛用的 ID、编号或名称。"""
    tracker = getattr(kb, "tracker", None)
    if not tracker or not (tracker.enabled or can_manage):
        return {}
    result = {}
    for field in visible_fields(kb, tracker):
        label = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", unicodedata.normalize("NFKC", field).strip())
        match = _KEY_FIELD.search(label)
        if match and (label in {"图号", "合同号", "资产号", "设备号", "料号"}
                      or re.search(r"[a-zA-Z\u3400-\u9fff]", label[:match.start()])):
            key = re.sub(r"[\s_-]+", "", label).casefold()
            result[key] = field
    return result


def _codes(name: str) -> set[str]:
    return {code.upper() for code in _MODEL_CODE.findall(unicodedata.normalize("NFKC", name))
            if any(character.isdigit() for character in code)}


def reviewed_objects(user, root_ids: set, *, focus_id=None) -> dict:
    """只核对在至少两个可见库出现的同一已登记对象，保留两边仍有效的原文入口。"""
    from .knowledge_hierarchy import assertion_queryset, fact_snapshot
    from .spreadsheet_rows import is_table_query_kb
    if len(root_ids) < 2:
        return {}
    libraries = KnowledgeBase.objects.filter(access.kb_q(user), Q(pk__in=root_ids) | Q(parent_id__in=root_ids))
    membership = {}
    for kb in libraries.select_related("parent"):
        owner = field_selection_owner(kb)
        if not is_table_query_kb(kb) and not (owner and owner.active_fields is not None):
            membership[kb.pk] = kb.parent_id or kb.pk
    rows = KnowledgeAssertion.objects.filter(document__kb_id__in=membership, status="verified", document__status="completed")
    visible_spaces = KnowledgeBase.objects.filter(access.kb_q(user), parent__isnull=True, table_query=False).exclude(
        category="business", active_fields__isnull=False)
    rows = rows.filter(Q(node__object__space__isnull=True) | Q(node__object__space__in=visible_spaces))
    groups = rows
    if focus_id is not None:
        focus_collections = [pk for pk, root in membership.items() if root == focus_id]
        groups = rows.filter(node__object_id__in=rows.filter(document__kb_id__in=focus_collections).values("node__object_id"))
    root = Coalesce("document__kb__parent_id", "document__kb_id", output_field=UUIDField())
    shared = groups.order_by().values("node__object_id").annotate(roots=Count(root, distinct=True)).filter(roots__gte=2)
    matched = assertion_queryset().filter(pk__in=rows.values("pk"), node__object_id__in=shared.values("node__object_id"))
    result = defaultdict(dict)
    for item in matched.order_by("pk").iterator(chunk_size=64):
        bucket = result[membership[item.document.kb_id]]
        if item.node.object_id in bucket:
            continue
        snapshot = fact_snapshot(item)
        if snapshot:
            bucket[item.node.object_id] = {"label": item.node.object.label, "ref": snapshot["relation_id"],
                                           "version": snapshot["fact_digest"]}
    return result


def suggestion(a: KnowledgeBase, b: KnowledgeBase, objects: dict, editable: set) -> dict | None:
    """返回可复核的信号和稳定指纹，端点传入顺序不影响结果。"""
    left, right = sorted((a, b), key=lambda kb: kb.pk)
    reasons = []
    left_objects, right_objects = objects.get(left.pk, {}), objects.get(right.pk, {})
    for pk in sorted(left_objects.keys() & right_objects.keys())[:3]:
        first, second = left_objects[pk], right_objects[pk]
        reasons.append({"signal": "object", "value": first["label"], "sources": [
            {"kb": kb.slug, "ref": obj["ref"], "version": obj["version"]}
            for kb, obj in ((left, first), (right, second))]})
    mentions = []
    for source, target in ((left, right), (right, left)):
        excerpt = _mention(source, target)
        if excerpt:
            mentions.append((source, target))
            reasons.append({"signal": "mention", "source": source.slug, "target": target.slug, "excerpt": excerpt})
    left_keys, right_keys = _identifiers(left, left.pk in editable), _identifiers(right, right.pk in editable)
    fields = sorted(left_keys.keys() & right_keys.keys())
    for field in fields[:3]:
        reasons.append({"signal": "field", "left": left_keys[field], "right": right_keys[field]})
    codes = sorted(_codes(left.name) & _codes(right.name))
    for code in codes[:3]:
        reasons.append({"signal": "identifier", "value": code})
    if not reasons:
        return None
    source, target = mentions[0] if len(mentions) == 1 else (left, right)
    kind = Kind.REFERENCES if len(mentions) == 1 else Kind.SHARED_KEY if fields else Kind.RELATED
    data = {"left": source.slug, "right": target.slug, "kind": str(kind), "reasons": reasons}
    raw = json.dumps([str(left.pk), str(right.pk), data], ensure_ascii=False, sort_keys=True).encode()
    return {**data, "stamp": hashlib.sha256(raw).hexdigest()}
