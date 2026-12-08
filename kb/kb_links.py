from __future__ import annotations

"""知识库关联的权限过滤与有界导航提示，不自动跨库读取正文。"""

import json
import threading
from itertools import chain

from django.core.exceptions import ValidationError
from django.db.models import Count, Q, UUIDField
from django.db.models.functions import Coalesce
from django.urls import reverse

from . import access
from .link_discovery import INVERSE, matches_suggestion, public_description, reviewed_objects, suggestion
from .models import Conversation, Document, KnowledgeBase, KnowledgeBaseLink


def managed_kbs(user):
    """管理页只列出当前用户可以管理的顶层知识库。"""
    rows = KnowledgeBase.objects.filter(parent__isnull=True).order_by('name', 'pk')
    rows = rows.filter(access.managed_q(user))
    return rows


def registration_edges(roots, *, user=None):
    from .models import TrackerReferenceLink
    deps = TrackerReferenceLink.objects.filter(
        Q(tracker__kb_id__in=roots) | Q(tracker__kb__parent_id__in=roots) | Q(library_id__in=roots),
        tracker__enabled=True)
    if user is not None:
        deps = deps.filter(access.kb_q(user, "tracker__kb__"))
    for dep in deps.select_related("tracker__kb__parent", "library").order_by("pk").iterator(chunk_size=100):
        root = access.root_kb(dep.tracker.kb)
        # Negative IDs keep automatic edges distinct from editable manual relationships.
        yield KnowledgeBaseLink(pk=-dep.pk, left=root, right=dep.library, source_is_left=True,
                                kind=KnowledgeBaseLink.Kind.REFERENCES, summary="登记追踪记录时参考此知识库。"), dep.tracker.kb


def graph_state(user, *, managed_only: bool = False) -> dict:
    """先按读权限截取图，再标记能编辑的两端；数量只统计可见的资料。"""
    from .chat_scope import visible_record_rows
    roots = managed_kbs(user) if managed_only else KnowledgeBase.objects.filter(
        access.kb_q(user), parent__isnull=True).order_by("name", "pk")
    nodes = list(roots.select_related("tracker").prefetch_related("shared_departments"))
    ids = [kb.pk for kb in nodes]
    by_id = {kb.pk: kb for kb in nodes}
    editable = set(ids) if managed_only else set(managed_kbs(user).values_list("pk", flat=True))
    documents = dict(Document.objects.filter(access.kb_q(user, "kb__"),
        Q(kb_id__in=ids) | Q(kb__parent_id__in=ids), status='completed')
        .annotate(root_id=Coalesce('kb__parent_id', 'kb_id', output_field=UUIDField()))
        .order_by().values('root_id').annotate(total=Count('pk')).values_list('root_id', 'total'))
    records = dict(visible_record_rows(user).filter(Q(tracker__kb_id__in=ids) | Q(tracker__kb__parent_id__in=ids), status='done')
        .annotate(root_id=Coalesce('tracker__kb__parent_id', 'tracker__kb_id', output_field=UUIDField()))
        .order_by().values('root_id').annotate(total=Count('pk')).values_list('root_id', 'total'))
    links = []
    edges = list(KnowledgeBaseLink.objects.filter(left_id__in=ids, right_id__in=ids))
    stamped_roots = {pk for edge in edges if edge.evidence_stamp for pk in (edge.left_id, edge.right_id)}
    objects = reviewed_objects(user, stamped_roots)
    plan_ids = {edge.digest_plan_id for edge in edges if edge.digest_plan_id}
    if plan_ids:
        from .digest_library_views import _plans
        plan_ids = set(_plans(user).filter(pk__in=plan_ids).values_list('pk', flat=True))
    for link in edges:
        left, right = by_id[link.left_id], by_id[link.right_id]
        source, target = (left, right) if link.source_is_left else (right, left)
        row = {"id": link.pk, "version": link.updated_at.isoformat(), "left": source.slug, "right": target.slug, "summary": link.summary,
               "kind": link.kind, "can_edit": {left.pk, right.pk} <= editable, "basis": "manual"}
        if link.digest_plan_id:
            row.update(basis="digest", can_edit=False)
            if link.digest_plan_id in plan_ids:
                row["plan_url"] = reverse("kb:digest_library_plan", args=[link.digest_plan_id])
        if link.evidence_stamp:
            current = suggestion(left, right, objects, editable)
            if current and current["stamp"] == link.evidence_stamp:
                if matches_suggestion(current, link.kind, source.slug, target.slug):
                    row.update(basis="confirmed", reasons=current["reasons"])
            else:
                row["basis"] = "changed"
        links.append(row)
    for edge, _ in registration_edges(ids, user=user):
        if edge.left_id in by_id and edge.right_id in by_id:
            links.append({"id":edge.pk, "version":"", "left":edge.left.slug, "right":edge.right.slug,
                          "kind":edge.kind, "summary":edge.summary, "basis":"tracker_reference", "can_edit":False})
    return {'ok': True, 'nodes': [{'slug': kb.slug, 'name': kb.name, 'category': kb.category,
        'department': kb.department, 'description': public_description(kb)[:200], 'can_edit': kb.pk in editable,
        'document_count': documents.get(kb.pk, 0), 'record_count': records.get(kb.pk, 0),
        'visibility':kb.visibility,'access_level':kb.access_level,'access_label':kb.access_label,
        'url': reverse("kb:manage_detail", args=[kb.slug]),
        'tracker_url': reverse("kb:tracker", args=[kb.slug]) if kb.category == "business" and not kb.table_query and
            (kb.pk in editable or getattr(getattr(kb, "tracker", None), "enabled", False)) else ""} for kb in nodes],
        'links': links, 'types': {kind.value: {"label": kind.label, "inverse": INVERSE.get(kind, kind.label),
            "directed": kind in INVERSE} for kind in KnowledgeBaseLink.Kind}}


def management_state(user) -> dict:
    """管理工具沿用仅列出可管理库的范围。"""
    return graph_state(user, managed_only=True)


def relationship_context(kbs, allowed, *, offset: int = 0, limit: int = 4, cap: int = 2000,
                         summary_chars: int = 350) -> dict:
    """仅给出有权访问的直接关联；子文档继承父库关联，游标按可见边计数。"""
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 100000:
        raise ValueError('offset 使用 0 至 100000 的整数。')
    roots = {}
    for kb in kbs:
        if not allowed(kb):
            continue
        root = kb.parent if kb.parent_id else kb
        if allowed(root):
            roots[root.pk] = root
    result = {'kind': 'kb_relationships', 'links': [], 'has_more': False, 'next_offset': None,
              'notice': '关系说明仅作选库线索。需要业务依据时用目标 kb_slug 读原文或查询追踪表，'
                        '字段未知才预览。更多直接关联可用 kb_relationships 分页查看。'}
    if not roots:
        return result
    rows = KnowledgeBaseLink.objects.filter(Q(left_id__in=roots) | Q(right_id__in=roots)).select_related(
        'left__tracker', 'right__tracker').order_by('pk')
    skipped = 0
    enabled_edges = (link for link, owner in registration_edges(roots) if allowed(owner))
    for link in chain(rows.iterator(chunk_size=100), enabled_edges):
        source, target = (link.left, link.right) if link.left_id in roots else (link.right, link.left)
        if not allowed(source) or not allowed(target):
            continue
        if skipped < offset:
            skipped += 1
            continue
        tracker = getattr(target, 'tracker', None)
        entry = {'from_kb_slug': source.slug, 'from_name': source.name, 'kb_slug': target.slug,
                 'name': target.name, 'category': target.category, 'has_tracker': bool(tracker and tracker.fields),
                 'summary': link.summary[:summary_chars], 'summary_truncated': len(link.summary) > summary_chars}
        if link.kind != KnowledgeBaseLink.Kind.RELATED:
            forward = (source.pk == link.left_id) == link.source_is_left
            label = link.get_kind_display()
            entry.update(relation_type=link.kind, relation=label if forward else INVERSE.get(link.kind, label))
        trial = {**result, 'links': result['links'] + [entry]}
        if len(result['links']) >= limit or len(json.dumps(trial, ensure_ascii=False, separators=(',', ':'))) > cap - 100:
            result.update(has_more=True, next_offset=offset + len(result['links']))
            break
        result['links'].append(entry)
    return result


def attach_relationships(result: dict, kbs, allowed, *, cap: int) -> dict:
    """优先保留已请求的正文/表格；余量不足时只提示按需查看关联，不挤掉事实数据。"""
    encode = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    available = max(0, min(2000, cap-len(encode(result))-30))
    hints = relationship_context(kbs, allowed, cap=available)
    if not hints['links'] and not hints['has_more']:
        return result
    candidate = {**result, 'kb_relationships': hints}
    if len(encode(candidate)) <= cap:
        return candidate
    candidate['kb_relationships'] = {'links': [], 'has_more': True,
        'notice': '当前库有可见的直接关联，按需调用 kb_relationships 查看；关系说明不是事实依据。'}
    return candidate if len(encode(candidate)) <= cap else result


class RelationshipScope:
    """把本会话的关联展开固定在首次实际使用的顶层库，关联库不产生第二跳。"""

    def __init__(self, allowed, conversation_id=None, user_id=None):
        self.allowed = allowed
        self.origin_id = None
        self.conversation_id = None
        self.user_id = user_id
        self.invalid = False
        self.lock = threading.RLock()
        if conversation_id is not None:
            conversation = Conversation.objects.filter(pk=conversation_id, user_id=user_id).first()
            if conversation is None:
                self.invalid = True
                return
            self.conversation_id = conversation.pk
            self.origin_id = conversation.relationship_origin
            if self.origin_id is None:
                # 已存在的会话优先沿用最早一次已发布引用，避免续聊把关联库当成新起点。
                for citations in conversation.messages.filter(role='ai', completion_status='complete').exclude(citations=[]).order_by('created_at').values_list('citations', flat=True).iterator(chunk_size=50):
                    for citation in citations:
                        if not isinstance(citation, dict) or not (citation.get('doc_id') or citation.get('kind') == 'tracker'):
                            continue
                        snapshot = citation.get('tracker_snapshot')
                        query = snapshot.get('query') if isinstance(snapshot, dict) else None
                        slug = citation.get('kb_slug') or (query.get('kb_slug') if isinstance(query, dict) else None)
                        kb = KnowledgeBase.objects.select_related('parent').filter(slug=slug).first() if slug else None
                        if kb is None and citation.get('doc_id'):
                            try:
                                doc = Document.objects.select_related('kb__parent').filter(pk=citation['doc_id']).first()
                                kb = doc.kb if doc else None
                            except (ValidationError, ValueError, TypeError):
                                kb = None
                        if kb:
                            self._claim(kb.parent_id or kb.pk)
                            break
                    if self.origin_id is not None:
                        break

    def _claim(self, kb_id):
        """原子设置一次；不因后续默认范围变更、重启或并行工具而换起点。"""
        if self.conversation_id:
            Conversation.objects.filter(pk=self.conversation_id, user_id=self.user_id, relationship_origin__isnull=True).update(relationship_origin=kb_id)
            self.origin_id = Conversation.objects.filter(pk=self.conversation_id, user_id=self.user_id).values_list('relationship_origin', flat=True).first()
        else:
            self.origin_id = kb_id

    def establish(self, kbs):
        """仅由真正读取的原文或有结果的台账查询建立起点；候选/预览不建立。"""
        with self.lock:
            if self.invalid or self.origin_id is not None:
                return
            for kb in kbs:
                root = kb.parent if kb.parent_id else kb
                if self.allowed(kb) and self.allowed(root):
                    self._claim(root.pk)
                    return

    def _origin(self):
        origin = KnowledgeBase.objects.filter(pk=self.origin_id).first() if self.origin_id else None
        return origin if origin and self.allowed(origin) else None

    def attach(self, result: dict, kbs, *, cap: int, establish: bool = False):
        """非起点的工具结果完全不携带其它关联，保留原始数据与输出预算。"""
        with self.lock:
            if establish:
                self.establish(kbs)
            origin = self._origin()
            if not origin or not any(self.allowed(kb) and (kb.parent_id or kb.pk) == origin.pk for kb in kbs):
                return result
            return attach_relationships(result, [origin], self.allowed, cap=cap)

    def describe(self, target=None, *, offset=0):
        """显式关联工具也受相同的一跳约束，不能通过指定关联库绕过。"""
        with self.lock:
            origin = self._origin()
            if not origin:
                return {'kind': 'kb_relationships', 'links': [], 'has_more': False, 'next_offset': None,
                        'notice': ('本会话的关联起点当前不可用，不展开关联；仍可检索有权访问的资料。' if self.origin_id is not None else
                                   '请先读取所选原文片段或查询有结果的台账，确定本会话的关联起点。')}
            if target and (target.parent_id or target.pk) != origin.pk:
                return {'kind': 'kb_relationships', 'links': [], 'has_more': False, 'next_offset': None,
                        'notice': '本会话只展开首次使用知识库的直接关联；关联库不再展开下一层关系。'}
            return relationship_context([origin], self.allowed, offset=offset, limit=8, cap=4000, summary_chars=1000)
