"""Manage MCP profiles for the signed-in owner only."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from kb.mcp_profiles import manage
from kb.models import PersonalMCPConnection


def profile_entries(user):
    # Connections are also removable by their owners after they lose admin access.
    rows = PersonalMCPConnection.objects.filter(user=user).order_by("name")
    return [{"id": str(row.pk), "url": row.url, "name": row.name, "allowed_tools": row.allowed_tools,
             "has_token": bool(row.encrypted_token), "allow_private": row.allow_private} for row in rows]


@login_required
@require_POST
@never_cache
@sensitive_post_parameters("mcp_token")
def update(request):
    ajax = request.headers.get("x-requested-with") == "XMLHttpRequest" or request.POST.get("action") == "discover"
    try:
        result = manage(request.user, request.POST)
    except ValueError as exc:
        if ajax:
            return JsonResponse({"ok": False, "message": str(exc)}, status=400)
        messages.error(request, str(exc))
    else:
        if ajax:
            return JsonResponse({"ok": True, **result})
        messages.success(request, result["message"])
    return redirect(reverse("accounts:profile") + "#mcp-connections")
