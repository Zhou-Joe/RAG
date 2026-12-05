"""Manage the signed-in user's Microsoft Entra connection."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from kb.models import PersonalEntraConnection
from kb.sharepoint_client import FolderError, pack, unpack
from kb.sharepoint_entra import importable_sources, save_profile


@login_required
@never_cache
@sensitive_post_parameters("sp_secret")
@sensitive_variables("config")
@require_http_methods(["GET", "POST"])
def connection(request):
    user = request.user
    if request.method == "GET":
        return JsonResponse({"configured": PersonalEntraConnection.objects.filter(user=user).exists()})
    action = request.POST.get("action")
    try:
        if action == "save":
            save_profile(user, request.POST.get("sp_tenant_id", ""), request.POST.get("sp_client_id", ""),
                         request.POST.get("sp_secret", ""))
            message = "个人 Entra 连接已保存。"
        elif action == "import":
            with transaction.atomic():
                source = importable_sources(user).select_for_update().filter(kb__slug=request.POST.get("source")).first()
                if not source:
                    raise Http404
                config = unpack(source)
                if not all(config.get(key) for key in ("tenant_id", "client_id", "secret")):
                    raise FolderError("此知识库尚未保存完整的 Entra 凭据。")
                save_profile(user, config["tenant_id"], config["client_id"], config["secret"], create_only=True)
                source.entra_owner = user
                source.connection = pack({k: v for k, v in config.items() if k not in ("tenant_id", "client_id", "secret")})
                source.save(update_fields=["entra_owner", "connection"])
            message = "已导入 Entra 连接，此知识库已改用个人设置。"
        elif action == "remove":
            PersonalEntraConnection.objects.filter(user=user).delete()
            message = "个人 Entra 连接已移除。"
        else:
            raise FolderError("未知操作。")
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, message)
    return redirect(reverse("accounts:profile") + "#entra-connection")
