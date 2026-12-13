"""Personal Teams sign-in. The browser never chooses a user, a CLI session or an Entra ID."""
import logging
import time
from uuid import UUID

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from kb import teams_signin as signin
from kb.teams_owner import check_chats, clean_chats
from .models import PersonalTeamsConnection

logger = logging.getLogger(__name__)
EXPIRED = "Teams 登录已失效，请退出后重新登录。"
UNAVAILABLE = "暂时无法连接 Teams，请稍后重试。"


def revoke_session(sender, instance, using, **kwargs):
    """Also revoke the private CLI session when an EnGenie user is deleted."""
    key = instance.session_key

    def cleanup():
        try:
            with signin.personal_session(key):
                if signin.home().is_dir():
                    signin.sign_out()
        except (signin.SignInError, OSError) as exc:
            logger.warning("Teams 个人登录清理失败（%s）", type(exc).__name__)

    transaction.on_commit(cleanup, using=using)


@login_required
@never_cache
@require_GET
def page(request):
    return render(request, "accounts/teams_personal.html", {"name": settings.TEAMS_OWNER_NAME})


def _error(message, status=400):
    return JsonResponse({"ok": False, "message": message}, status=status)


def _disconnect(conn):
    PersonalTeamsConnection.objects.filter(pk=conn.pk, session_key=conn.session_key).delete()


def _bind(conn, who):
    """Finish a device login once. Only the verified CLI identity can claim the unique object ID."""
    object_id = UUID(who["object_id"])
    if conn.object_id is None:
        now = timezone.now()
        try:
            with transaction.atomic():
                PersonalTeamsConnection.objects.filter(
                    pk=conn.pk, session_key=conn.session_key, object_id__isnull=True,
                ).update(object_id=object_id, account=who["account"], linked_at=now, updated_at=now)
        except IntegrityError:
            _disconnect(conn)
            return _error("此 Teams 账号已连接其他 EnGenie 用户。", 409)
        conn.refresh_from_db()
    if conn.object_id != object_id or conn.account != who["account"]:
        _disconnect(conn)
        return _error(EXPIRED, 409)


def _save_chats(conn, chats):
    # Refresh the cursors under lock. The poller may have advanced them while the user was editing.
    with transaction.atomic():
        current = PersonalTeamsConnection.objects.select_for_update().get(
            pk=conn.pk, session_key=conn.session_key, object_id=conn.object_id, user__is_active=True)
        if current.chats != chats:
            start = str(int(time.time() * 1000))
            current.cursors = {chat: current.cursors.get(chat, start) for chat in chats}
            current.chats = chats
            current.save(update_fields=["cursors", "chats", "updated_at"])
    return current.chats


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def api(request):
    action = "status" if request.method == "GET" else request.POST.get("action")
    if action not in ("status", "start", "signout", "list", "chats", "check"):
        return _error("无法识别的操作。")
    if not request.user.is_active:
        return _error("账号已停用。", 403)
    data = dict(ok=True, installed=signin.installed(), signed_in=False, connected=False,
                account="", name="", signin=None, last=None, chats=[])
    connections = PersonalTeamsConnection.objects.filter(user=request.user)
    if action == "signout":
        connections.delete()
        return JsonResponse(data)
    if action == "start":
        if not data["installed"]:
            return _error("服务器尚未安装 Teams 命令行工具，请联系管理员。", 503)
        conn, _ = PersonalTeamsConnection.objects.get_or_create(user=request.user)
    else:
        conn = connections.first()
    if conn is None:
        return JsonResponse(data) if action == "status" else _error(EXPIRED, 409)

    data["connected"] = bool(conn.object_id)
    data["account"] = conn.account
    try:
        with signin.personal_session(conn.session_key):
            if action == "start" and not conn.object_id and not signin.identity_file():
                data["signin"] = signin.start()
                if not connections.filter(session_key=conn.session_key).exists():
                    signin.sign_out()
                    return _error(EXPIRED, 409)
                return JsonResponse(data)
            data["signin"] = signin.pending()
            last = signin.last_result()
            if last:
                data["last"] = dict(ok=bool(last.get("ok")), at=last.get("at"),
                                    message="" if last.get("ok") else "登录未完成，请重新登录。")
            if not data["installed"] or not signin.identity_file():
                if action != "status":
                    return _error(EXPIRED, 409)
                if conn.object_id:
                    data["error"] = EXPIRED
                return JsonResponse(data)
            who = signin.identity(fresh=action != "status" or conn.object_id is None)
            error = _bind(conn, who)
            if error is not None:
                return error
            data.update(signed_in=True, connected=True, account=conn.account, name=who.get("name") or "",
                        signin=None, chats=conn.chats)
            if action == "list":
                data["recent"] = signin.list_chats()
            elif action == "chats":
                try:
                    chats = clean_chats(request.POST.get("chats", ""))
                except ValueError as exc:
                    return _error(str(exc))
                data["chats"] = _save_chats(conn, chats)
            elif action == "check":
                data["unreadable"] = check_chats(conn.chats)
    except (PersonalTeamsConnection.DoesNotExist, signin.NotSignedIn):
        if action != "status":
            return _error(EXPIRED, 409)
        data["error"] = EXPIRED
    except (signin.SignInError, OSError):
        if action != "status":
            return _error(UNAVAILABLE, 503)
        data["error"] = UNAVAILABLE
    return JsonResponse(data)
