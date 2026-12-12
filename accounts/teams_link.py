"""Pair a signed-in EnGenie account with a verified Teams sender in private chat."""
from datetime import timedelta
import hashlib
import re
import secrets
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from .models import TeamsChatLink

LIFETIME = timedelta(minutes=10)
INVALID = "无法绑定 Teams，请检查账号是否已绑定，或在个人设置中重新生成绑定码。"


def _uuid(value):
    try:
        identifier = UUID(str(value))
    except ValueError:
        return None
    return identifier if identifier.int else None


def _scope():
    tenant = _uuid(getattr(settings, "TEAMS_TENANT_ID", None))
    app = _uuid(getattr(settings, "TEAMS_APP_ID", None))
    return {"tenant_id": tenant, "app_id": app} if tenant and app else None


def _sender(tenant_id, app_id, object_id):
    scope, sender = _scope(), _uuid(object_id)
    if not scope or not sender or scope != {"tenant_id": _uuid(tenant_id), "app_id": _uuid(app_id)}:
        return None
    return {**scope, "object_id": sender}


def linked_identity(tenant_id, app_id, object_id):
    sender = _sender(tenant_id, app_id, object_id)
    if not sender:
        return None
    return TeamsChatLink.objects.select_related("user").filter(**sender, user__is_active=True).first()


def linked_user(tenant_id, app_id, object_id):
    row = linked_identity(tenant_id, app_id, object_id)
    return row.user if row else None


@sensitive_variables()
def _digest(scope, code):
    raw = f"teams-chat:{scope['tenant_id']}:{scope['app_id']}:{code.upper()}"
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


@sensitive_variables()
def _generate(user, scope):
    code = secrets.token_hex(10).upper()
    pending = {"code_digest": _digest(scope, code), "expires_at": timezone.now() + LIFETIME}
    # Never replace a linked identity, even if another request consumed the code concurrently.
    try:
        with transaction.atomic():
            rows = TeamsChatLink.objects.filter(user=user, **scope, object_id__isnull=True)
            if not rows.update(**pending):
                TeamsChatLink.objects.create(user=user, **scope, **pending)
    except IntegrityError:
        raise ValueError("绑定状态已更改，请刷新页面。") from None
    return code


@sensitive_variables()
def consume(code, tenant_id, app_id, object_id):
    """Only call from a verified private Teams activity. Never look up a user by email."""
    sender = _sender(tenant_id, app_id, object_id)
    if not sender or not isinstance(code, str) or not re.fullmatch(r"[a-fA-F0-9]{20}", code):
        raise ValueError(INVALID)
    object_id = sender.pop("object_id")
    now = timezone.now()
    pending = TeamsChatLink.objects.filter(**sender, code_digest=_digest(sender, code),
                                         object_id__isnull=True, expires_at__gt=now)
    try:
        with transaction.atomic():
            # A single conditional UPDATE claims the code. Replays cannot match after it commits.
            if pending.update(object_id=object_id, linked_at=now, code_digest=None, expires_at=None):
                row = TeamsChatLink.objects.select_related("user").get(**sender, object_id=object_id)
                if row.user.is_active:
                    return row.user
                row.delete()
    except IntegrityError:
        # The Teams identity already belongs to another user. Burn only this pending code.
        pending.delete()
    raise ValueError(INVALID)


def profile_context(user):
    scope = _scope()
    if not scope or not user.is_authenticated or not user.is_active:
        return {"teams_chat_enabled": False}
    row = TeamsChatLink.objects.filter(user=user, **scope).only("linked_at", "expires_at").first()
    return {"teams_chat_enabled": True, "teams_chat_linked": bool(row and row.linked_at),
            "teams_chat_pending": bool(row and row.expires_at and row.expires_at > timezone.now())}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def pairing(request):
    scope = _scope()
    if not scope or not request.user.is_active:
        raise Http404
    if request.method == "GET":
        status = profile_context(request.user)
        return JsonResponse({"linked": status["teams_chat_linked"], "pending": status["teams_chat_pending"]})
    action = request.POST.get("action")
    if action == "generate":
        try:
            code = _generate(request.user, scope)
        except ValueError as exc:
            return JsonResponse({"message": str(exc)}, status=409)
        return JsonResponse({"code": code, "expires_in": int(LIFETIME.total_seconds())})
    if action in ("unlink", "cancel"):
        rows = TeamsChatLink.objects.filter(user=request.user, **scope, object_id__isnull=action == "cancel")
        rows.delete()
        return JsonResponse({"ok": True})
    return JsonResponse({"message": "未知操作。"}, status=400)
