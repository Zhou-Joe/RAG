"""Manage MCP profiles for the signed-in owner only."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import get_language
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST

from kb import mcp_oauth
from kb.mcp_profiles import manage
from kb.models import PersonalMCPConnection


def profile_entries(user):
    # Connections are also removable by their owners after they lose admin access.
    rows = PersonalMCPConnection.objects.filter(user=user).select_related("oauth").order_by("name")
    return [{"id": str(row.pk), "url": row.url, "name": row.name, "allowed_tools": row.allowed_tools,
             "oauth": hasattr(row, "oauth"), "has_token": bool(row.encrypted_token),
             "allow_private": row.allow_private} for row in rows]


def _callback_url(request):
    return request.build_absolute_uri(reverse("accounts:mcp_oauth_callback"))


@require_GET
@never_cache
def oauth_callback(request):
    # This tab has no opener. The original form polls only its own signed-in session.
    english = get_language() == "en"
    try:
        if not request.user.is_authenticated:
            raise ValueError()
        mcp_oauth.callback(request.user, request.session.session_key, request.GET, _callback_url(request))
    except ValueError:
        text = ("Authorization failed or expired. Close this tab and retry in EnGenie." if english else
                "授权未完成或已过期。请关闭本页，回到 EnGenie 重新授权。")
    else:
        text = ("Authorized. Return to EnGenie to select read-only tools and save the connection." if english else
                "授权成功。请关闭本页，回到 EnGenie 选择只读工具并保存连接。")
    response = HttpResponse(text, content_type="text/plain; charset=utf-8")
    response["Referrer-Policy"] = "no-referrer"
    return response


@login_required
@require_POST
@never_cache
@sensitive_post_parameters("mcp_token")
def update(request):
    ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or request.POST.get("action") == "discover"
    try:
        if request.POST.get("action") == "oauth_start":
            result = mcp_oauth.start(request.user, request.session.session_key, request.POST, _callback_url(request))
            return JsonResponse({"ok": True, **result})
        if request.POST.get("action") == "oauth_status":
            row = mcp_oauth.pending(request.user, request.session.session_key, request.POST.get("oauth_grant"))
            return JsonResponse({"ok": True, "ready": row.status == "ready"})
        result = manage(request.user, request.POST, session=request.session.session_key)
    except ValueError as exc:
        if ajax:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        messages.error(request, str(exc))
    else:
        if ajax:
            return JsonResponse({"ok": True, **result})
        messages.success(request, result["message"])
    return redirect(reverse("accounts:profile") + "#mcp-connections")
