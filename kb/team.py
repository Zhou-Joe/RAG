"""管理共享知识库的贡献者并记录来源访问。"""
from __future__ import annotations

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from . import access
from .models import DEPARTMENT_GENERAL, Document, KnowledgeBase


def readers(kb: KnowledgeBase) -> QuerySet:
    users = get_user_model().objects.filter(is_active=True)
    if kb.department != DEPARTMENT_GENERAL:
        departments = [kb.department, *kb.shared_department_names]
        users = users.filter(Q(profile__department__in=departments) |
                             Q(profile__memberships__department__name__in=departments))
    return users.distinct().order_by("username")


@login_required
@require_http_methods(["GET", "POST"])
@transaction.atomic
def settings_view(request: HttpRequest, slug: str) -> HttpResponse:
    """由知识库创建者添加或移除贡献者。"""
    owned = KnowledgeBase.objects.filter(created_by=request.user)
    if request.method == "POST":
        owned = owned.select_for_update()
    kb = get_object_or_404(owned, slug=slug)
    if not access.can_manage_contributors(request.user, kb):
        raise Http404("知识库不存在")
    accepts_uploads = access.file_upload_libraries().filter(pk=kb.pk).exists()
    candidates = readers(kb)
    contributors = kb.contributors.order_by("username").only("id", "username")
    if request.method == "GET" and not accepts_uploads and not contributors.exists():
        return redirect("kb:manage_detail", slug=slug)
    error = ""
    if request.method == "POST":
        action = request.POST.get("action")
        member = request.POST.get("member", "")
        if action not in ("grant", "revoke"):
            error = "请选择有效的操作。"
        elif not member.isascii() or not member.isdigit() or len(member) > 18:
            error = "请选择团队成员。"
        elif action == "revoke":
            kb.contributors.remove(member)
        else:
            account = candidates.filter(pk=member).first() if accepts_uploads else None
            if account is None:
                error = "请选择有权查看此库的成员。"
            else:
                kb.contributors.add(account)
        if not error:
            messages.success(request, "贡献者权限已更新。")
            return redirect("kb:team_settings", slug=slug)
    return render(request, "kb/team_settings.html", {
        "kb": kb, "error": error, "accepts_uploads": accepts_uploads,
        "candidates": candidates.exclude(contribution_libraries=kb).only("id", "username", "first_name", "last_name"),
        "contributors": contributors,
    }, status=400 if error else 200)


def record_source_visit(user, doc):
    from django.utils import timezone
    from .models import SourceVisitDay
    if doc.kb.visibility == "shared" and doc.status == Document.Status.COMPLETED:
        SourceVisitDay.objects.get_or_create(user=user, day=timezone.localdate())
