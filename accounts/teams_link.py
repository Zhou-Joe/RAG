"""Pair a signed-in EnGenie account with a verified Teams sender in private chat."""
from datetime import timedelta
import hashlib
import re
import secrets
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_http_methods

from .models import TeamsChatLink

LIFETIME = timedelta(minutes=10)
INVALID = "无法绑定 Teams，请检查账号是否已绑定，或在个人设置中重新生成绑定码。"
# 「共用账号」通道（kb/teams_owner.py）没有机器人应用：租户一栏记这个固定标记，应用一栏记已登录账号的 Entra 对象 ID。
# 同一张表、同一个绑定码；站点换了登录账号，旧绑定自然失效。
OWNER_CHANNEL = UUID("5c2b7f10-3a4e-4c8d-9b61-7e0d2f8a4c13")
# Personal connections use a server-generated session key instead of a pairing code.
PERSONAL_CHANNEL = UUID("6fd4071f-a3ec-4169-883a-58fb2df4cd70")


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


def _signed_owner():
    from kb.teams_signin import site_identity_file
    return site_identity_file()


def owner_scope():
    """The owner channel's scope: empty until an account has signed in there."""
    app = _uuid(_signed_owner().get("object_id"))
    return {"tenant_id": OWNER_CHANNEL, "app_id": app} if app else None


def _owner_itself():
    """The signed-in account as a sender: the owner asking in Teams is addressed by its own object ID."""
    scope = owner_scope()
    return {**scope, "object_id": scope["app_id"]} if scope else None


def owner_user():
    """The EnGenie user the signed-in account itself asks as, or None."""
    row = TeamsChatLink.objects.select_related("user").filter(**(_owner_itself() or {"pk": -1}),
                                                            user__is_active=True).first()
    return row.user if row and row.linked_at else None


def bind_owner(user):
    """The signed-in account itself asks as this EnGenie user (done on the site page by a site admin).
    → False while nobody is signed in, or when either side is already linked to another identity."""
    sender, user = _owner_itself(), user
    if not sender or not getattr(user, "is_authenticated", False) or not user.is_active:
        return False
    try:
        with transaction.atomic():
            TeamsChatLink.objects.get_or_create(user=user, **sender, defaults={"linked_at": timezone.now()})
    except IntegrityError:
        return False
    return True


def channels():
    """The channels this site has: the configured bot, and the signed-in owner account."""
    return [scope for scope in (_scope(), owner_scope()) if scope]


def _named(tenant_id, app_id):
    """The scope a (tenant, app) pair names, or None when it is not one of this site's channels."""
    wanted = {"tenant_id": _uuid(tenant_id), "app_id": _uuid(app_id)}
    return wanted if None not in wanted.values() and wanted in channels() else None


def _sender(tenant_id, app_id, object_id):
    scope, sender = _named(tenant_id, app_id), _uuid(object_id)
    if not scope or not sender:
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
def _pending(user, scope, code):
    """Store one pairing code for one channel. False when this user is already linked there."""
    fields = {"code_digest": _digest(scope, code), "expires_at": timezone.now() + LIFETIME}
    try:
        with transaction.atomic():
            rows = TeamsChatLink.objects.filter(user=user, **scope, object_id__isnull=True)
            if not rows.update(**fields):
                TeamsChatLink.objects.create(user=user, **scope, **fields)
    except IntegrityError:
        # Never replace a linked identity, even if another request consumed the code concurrently.
        return False
    return True


@sensitive_variables()
def _generate(user, scopes=None):
    """One pairing code, stored for every channel given (default: all this site has)."""
    code = secrets.token_hex(10).upper()
    wanted = [scopes] if isinstance(scopes, dict) else channels() if scopes is None else scopes
    stored = [_pending(user, scope, code) for scope in wanted]   # every channel, not only the first that takes it
    return code if any(stored) else None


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
    enabled = channels() if user.is_authenticated and user.is_active else []
    if not enabled:
        return {"teams_chat_enabled": False}
    query = Q()
    for scope in enabled:
        query |= Q(**scope)
    rows = list(TeamsChatLink.objects.filter(query, user=user))
    linked = [any(row.linked_at and {"tenant_id": row.tenant_id, "app_id": row.app_id} == scope for row in rows)
              for scope in enabled]
    signed = _signed_owner()
    owner_on = bool(_uuid(signed.get("object_id")))
    return {"teams_chat_enabled": True,
            "teams_chat_linked": any(linked),
            # Linked on some channels but not all: the page offers a code for the others.
            "teams_chat_partial": any(linked) and not all(linked),
            "teams_chat_pending": any(row.expires_at and row.expires_at > timezone.now() for row in rows),
            "teams_chat_bot": bool(_scope()),
            "teams_chat_owner": (signed.get("name") or signed.get("account") or "") if owner_on else "",
            # One command for every channel: the owner channel only hears "Hi <name> …", the bot accepts it too.
            "teams_chat_trigger": settings.TEAMS_OWNER_NAME if owner_on else ""}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_variables()
def pairing(request):
    if not channels() or not request.user.is_active:
        raise Http404
    if request.method == "GET":
        status = profile_context(request.user)
        return JsonResponse({"linked": status["teams_chat_linked"], "pending": status["teams_chat_pending"]})
    action = request.POST.get("action")
    if action == "generate":
        code = _generate(request.user)
        if not code:
            return JsonResponse({"message": "绑定状态已更改，请刷新页面。"}, status=409)
        return JsonResponse({"code": code, "expires_in": int(LIFETIME.total_seconds())})
    if action in ("unlink", "cancel"):
        for scope in channels():
            TeamsChatLink.objects.filter(user=request.user, **scope, object_id__isnull=action == "cancel").delete()
        return JsonResponse({"ok": True})
    return JsonResponse({"message": "未知操作。"}, status=400)
