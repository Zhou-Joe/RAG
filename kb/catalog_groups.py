"""Private, account-owned groups of top-level knowledge bases."""
import json
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import access
from .models import KnowledgeBase, KnowledgeBaseGroup


def group_context(user, key, libraries):
    groups = list(KnowledgeBaseGroup.objects.filter(user=user))
    active = next((group for group in groups if str(group.pk) == key), None)
    if key and active is None:
        raise Http404
    members = set(active.libraries.filter(pk__in=[k.pk for k in libraries]).values_list("pk", flat=True)) if active else set()
    return {"library_groups": groups, "active_group": active, "group_members": members,
            "group_choices": libraries, "group_libraries": [k for k in libraries if k.pk in members]}


@login_required
@require_POST
def save_group(request, pk=None):
    if not access.can_use_kbs(request.user):
        raise Http404
    ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
    url = reverse("kb:manage_list")
    try:
        with transaction.atomic():
            group = (get_object_or_404(KnowledgeBaseGroup.objects.select_for_update(), pk=pk, user=request.user)
                     if pk else KnowledgeBaseGroup(user=request.user))
            if pk and request.POST.get("revision") != str(group.revision):
                raise ValueError("分组已更新，请重新打开后再编辑。")
            if pk and request.POST.get("action") == "delete":
                group.delete()
                return JsonResponse({"ok": True, "group": ""}) if ajax else redirect(url)
            name = request.POST.get("name", "").strip()
            if not name or len(name) > 80:
                raise ValueError("请输入不超过 80 个字符的分组名称。")
            try:
                values = (json.loads(request.POST["library_ids"]) if "library_ids" in request.POST
                          else request.POST.getlist("libraries"))
                if not isinstance(values, list) or not all(isinstance(key, str) for key in values):
                    raise ValueError
                ids = {UUID(key) for key in values}
            except (ValueError, TypeError):
                raise ValueError("所选知识库不可用，请刷新后重试。") from None
            allowed = KnowledgeBase.objects.filter(parent__isnull=True, pk__in=ids).filter(access.visible_q(request.user))
            if allowed.count() != len(ids):
                raise ValueError("所选知识库不可用，请刷新后重试。")
            group.name = name
            if pk:
                group.revision += 1
            group.save()
            group.libraries.set(ids)
    except (IntegrityError, ValueError) as exc:
        message = "已有同名分组。" if isinstance(exc, IntegrityError) else str(exc)
        if ajax:
            return JsonResponse({"ok": False, "message": message}, status=400)
        messages.error(request, message)
        return redirect(url + (f"?group={pk}" if pk else ""))
    if ajax:
        return JsonResponse({"ok": True, "group": str(group.pk)})
    return redirect(f"{url}?group={group.pk}")
