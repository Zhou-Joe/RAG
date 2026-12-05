from __future__ import annotations

"""知识图谱的可见范围、建议审核和关联编辑。"""

import json

from django.contrib.auth.decorators import login_required, user_passes_test
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access
from .kb_links import graph_state, managed_kbs
from .link_discovery import INVERSE, matches_suggestion, reviewed_objects, suggestion
from .models import KnowledgeBaseLink


@login_required
def graph_home(request) -> HttpResponse:
    """跨库图是默认入口；原有资料、批次和事实的深链接仍在原上下文打开。"""
    document_keys = {"kb", "document", "run", "q", "format", "status", "offset", "node"}
    if document_keys.intersection(request.GET) or request.headers.get("x-requested-with") == "XMLHttpRequest":
        from .graph_views import graph_view
        return graph_view(request)
    return render(request, "kb/library_graph.html", {"focus_slug": request.GET.get("focus", "")[:100]})


@login_required
@never_cache
@require_http_methods(["GET"])
def suggestions(request, slug: str) -> JsonResponse:
    """只计算所选库与可管理候选库之间的依据，检查现有边后再返回。"""
    position = request.GET.get("offset", "0")
    if not position.isascii() or not position.isdecimal() or len(position) > 8:
        return JsonResponse({"ok": False, "message": "建议页位置无效。"}, status=400)
    offset = int(position)
    roots = managed_kbs(request.user).select_related("tracker")
    source = get_object_or_404(roots, slug=slug)
    neighbors = KnowledgeBaseLink.objects.filter(left=source).values_list("right_id", flat=True)
    incoming = KnowledgeBaseLink.objects.filter(right=source).values_list("left_id", flat=True)
    candidates = list(roots.exclude(pk=source.pk).exclude(pk__in=neighbors).exclude(pk__in=incoming))
    editable = {source.pk} | {kb.pk for kb in candidates}
    objects = reviewed_objects(request.user, editable, focus_id=source.pk)
    found = []
    for other in candidates:
        item = suggestion(source, other, objects, editable)
        if item:
            found.append(item)
    priority = {"object": 0, "mention": 1, "identifier": 2, "field": 3}
    found.sort(key=lambda item: (min(priority[r["signal"]] for r in item["reasons"]), -len(item["reasons"])))
    end = offset + 12
    return JsonResponse({"ok": True, "suggestions": found[offset:end], "total": len(found),
                         "next_offset": end if end < len(found) else None})


@user_passes_test(access.can_use_kbs)
@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def connections(request, *, managed_only: bool = True) -> JsonResponse:
    """图谱允许只读浏览，修改始终要求两端的管理权限。"""
    if request.method == 'GET':
        return JsonResponse(graph_state(request.user, managed_only=managed_only))
    try:
        body = json.loads(request.body)
        if not isinstance(body, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'message': '请求内容无效。'}, status=400)
    if body.get('action') == 'delete':
        try:
            link_id = int(body.get('id', ''))
        except (TypeError, ValueError):
            return JsonResponse({'ok': False, 'message': '关联编号无效。'}, status=400)
        link = get_object_or_404(KnowledgeBaseLink.objects.select_related('left', 'right'), pk=link_id)
        if not access.can_manage_kb(request.user, link.left) or not access.can_manage_kb(request.user, link.right):
            raise Http404('关联不存在')
        query = KnowledgeBaseLink.objects.filter(pk=link.pk)
        if link.digest_plan_id:
            return _conflict("此依赖由跨库分析计划维护。")
        if "version" in body:
            if body["version"] != link.updated_at.isoformat():
                return _conflict()
            query = query.filter(updated_at=link.updated_at)
        if not query.delete()[0]:
            return _conflict()
    elif body.get('action') == 'save':
        summary = body.get('summary', '')
        if not isinstance(summary, str) or len(summary.strip()) > 1000:
            return JsonResponse({'ok': False, 'message': '关系说明最多 1000 字，也可以留空。'}, status=400)
        pair = []
        for key in ('left', 'right'):
            slug = body.get(key)
            if not isinstance(slug, str) or not slug:
                return JsonResponse({'ok': False, 'message': '请选择两个不同的知识库。'}, status=400)
            pair.append(get_object_or_404(managed_kbs(request.user).select_related("tracker"), slug=slug))
        if pair[0].pk == pair[1].pk:
            return JsonResponse({'ok': False, 'message': '请选择两个不同的知识库。'}, status=400)
        left, right = sorted(pair, key=lambda kb: kb.pk)
        if KnowledgeBaseLink.objects.filter(left=left, right=right, digest_plan__isnull=False).exists():
            return _conflict("此依赖由跨库分析计划维护。")
        changes = {"summary": summary.strip()}
        if "kind" in body:
            kind = body["kind"]
            if kind not in KnowledgeBaseLink.Kind.values:
                return JsonResponse({"ok": False, "message": "请选择有效的关系类型。"}, status=400)
            changes.update(kind=kind, source_is_left=kind not in INVERSE or pair[0] == left)
        if "stamp" in body:
            editable = {left.pk, right.pk}
            current = suggestion(left, right, reviewed_objects(request.user, editable), editable)
            if not current or current["stamp"] != body["stamp"]:
                return _conflict("建议依据已变化，请重新查看建议。")
            matching = matches_suggestion(current, changes.get("kind"), pair[0].slug, pair[1].slug)
            changes["evidence_stamp"] = current["stamp"] if matching else ""
        defaults = {**changes, "created_by": request.user}
        if "version" in body:
            link = KnowledgeBaseLink.objects.filter(left=left, right=right).first()
            if not link or link.updated_at.isoformat() != body["version"]:
                return _conflict()
            if "kind" in changes and (link.kind != changes["kind"] or link.source_is_left != changes["source_is_left"]):
                changes["evidence_stamp"] = ""
            updated = KnowledgeBaseLink.objects.filter(pk=link.pk, updated_at=link.updated_at).update(**changes, updated_at=timezone.now())
            if not updated:
                return _conflict()
        elif body.get("create_only") or "stamp" in body:
            link, created = KnowledgeBaseLink.objects.get_or_create(left=left, right=right, defaults=defaults)
            if not created and not ("stamp" in body and link.evidence_stamp == body["stamp"]
                                    and all(getattr(link, key) == value for key, value in changes.items())):
                return _conflict()
        else:
            # 旧版客户端只传备注时，保留新版已设置的类型、方向和确认依据。
            if "kind" in changes:
                changes["evidence_stamp"] = ""
            KnowledgeBaseLink.objects.update_or_create(left=left, right=right, defaults=changes, create_defaults=defaults)
    else:
        return JsonResponse({'ok': False, 'message': '不支持的操作。'}, status=400)
    return JsonResponse(graph_state(request.user, managed_only=managed_only))


def _conflict(message: str = "关联已被修改，请查看最新状态。") -> JsonResponse:
    return JsonResponse({"ok": False, "message": message}, status=409)
