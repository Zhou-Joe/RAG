"""命令面板（Ctrl/⌘ K）的候选数据：当前用户可见的顶层知识库与最近会话。"""
from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.db.models import Exists, OuterRef, Q
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from . import access
from .models import Conversation, KnowledgeBase, KnowledgeBasePin

LIBRARY_LIMIT = 300
CONVERSATION_LIMIT = 30


@login_required
@require_GET
def palette(request):
    """返回面板搜索用的库与会话；名称原样返回，前端只按纯文本渲染。

    库范围与知识库中心一致（visible_kbs），会话范围与问答页侧栏一致（conversation_q）。
    """
    user = request.user
    query = request.GET.get("q", "").strip()[:200]
    pins = KnowledgeBasePin.objects.filter(user=user, kb_id=OuterRef("pk"))
    visible = (KnowledgeBase.objects.filter(access.visible_q(user), parent=None)
               .annotate(pinned=Exists(pins)).order_by("-pinned", "name", "pk"))
    recent = (Conversation.objects.filter(access.conversation_q(user), user=user)
              .order_by("-updated_at", "pk"))
    if query:
        visible = visible.filter(Q(name__icontains=query) | Q(description__icontains=query))
        recent = recent.filter(Q(title__icontains=query) | Q(kb__name__icontains=query))
    libraries = []
    for name, description, slug, pinned in visible.values_list("name", "description", "slug", "pinned")[:LIBRARY_LIMIT]:
        # Keep matches visible to the client even when the text is far into a long description.
        offset = description.lower().find(query.lower()) if query else 0
        start = max(0, offset - 24)
        hint = ("…" if start else "") + description[start:start + max(80, len(query) + 24)]
        libraries.append({"name": name, "hint": hint, "pinned": pinned,
                          "href": reverse("kb:manage_detail", args=[slug])})
    conversations = [{"thread": thread, "title": title, "updated": updated.isoformat(), "library": library or ""}
                     for thread, title, updated, library in
                     recent.values_list("thread_id", "title", "updated_at", "kb__name")[:CONVERSATION_LIMIT]]
    response = JsonResponse({"libraries": libraries, "conversations": conversations})
    response["Cache-Control"] = "private, no-store"
    return response
