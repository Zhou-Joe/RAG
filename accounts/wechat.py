"""Personal WeChat ClawBot pairing. No inbound webhook and no user-supplied remote identity."""
import base64
import re
from datetime import timedelta
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods
from PIL import Image, ImageOps
from reportlab.graphics.barcode import qrencoder

from kb import wechat_ilink as ilink
from kb.wechat_connection import (LEASE, PENDING, CredentialKeyReadError, InvalidBinding, State, enabled,
                                  invalidate, pairing_allowed, seal, unseal)
from .models import WeChatConnection

TICKET_LIFETIME = timedelta(seconds=120)
STALE = "微信连接已变化，请刷新页面。"
UNAVAILABLE = "暂时无法连接微信，请稍后重试。"
ERRORS = {
    "duplicate": "该微信已绑定其他 EnGenie 账号，请先在原账号中断开连接。",
    "blocked": "微信验证未通过，请重新扫码。",
    "bound": "此微信已绑定其他服务，请在微信中检查 ClawBot 连接。",
    "key": "微信连接凭据不可用，请重新连接或联系管理员。",
    "storage": "暂时无法读取微信连接凭据，请稍后重试。",
    "expired": "微信登录已失效，请重新扫码。",
    "network": "暂时收不到微信消息，正在自动重连。",
    "send": "上次回复未能送达，请在微信中重新提问。",
}


@login_required
@never_cache
@require_GET
def page(request):
    return render(request, "accounts/wechat.html")


@sensitive_variables()
def _qr_data(content):
    """Encode the Tencent link locally. Never visit it or send it to a QR service."""
    if not isinstance(content, str) or not content or len(content.encode()) > 1024:
        raise ValueError("Invalid QR content")
    code = qrencoder.QRCode(None, qrencoder.QRErrorCorrectLevel.M)
    code.addData(content)
    code.make()
    n = code.getModuleCount()
    image = Image.new("L", (n, n))
    image.putdata([0 if dot else 255 for row in code.modules for dot in row])
    image = ImageOps.expand(image, border=4, fill=255)
    size = (n + 8) * 8
    out = BytesIO()
    image.resize((size, size), Image.Resampling.NEAREST).save(out, format="PNG")
    return "data:image/png;base64," + base64.b64encode(out.getvalue()).decode()


def _error(message, status=400):
    return JsonResponse({"ok": False, "message": message}, status=status)


def _row(link):
    return WeChatConnection.objects.filter(pk=link.pk, user_id=link.user_id, session_key=link.session_key)


def _broken(link):
    invalidate(_row(link).filter(encrypted_config=link.encrypted_config, state=link.state), reason="key")
    return _status(_row(link).first())


@sensitive_variables()
def _status(link=None, *, message=""):
    data = {"ok": True, "enabled": enabled(), "state": link.state if link else "off", "online": False}
    if link:
        data["session"] = link.session_key.hex
        if link.state in PENDING:
            if not link.expires_at or link.expires_at <= timezone.now():
                invalidate(_row(link).filter(state__in=PENDING), State.EXPIRED)
                return _status(_row(link).first())
            if data["enabled"]:
                try:
                    url = unseal(link)["url"]
                except (InvalidBinding, KeyError):
                    return _broken(link)
                data["expires_at"] = link.expires_at.isoformat()
                if link.state == State.WAITING:
                    data["qr"] = _qr_data(url)
        elif link.state == State.CONNECTED and data["enabled"]:
            try:
                config = unseal(link)
            except InvalidBinding:
                return _broken(link)
            if config.get("bot") != link.bot_id or config.get("peer") != link.peer_id:
                return _broken(link)
            data["last_seen"] = link.last_seen.isoformat() if link.last_seen else None
            data["online"] = bool(link.last_seen and link.last_seen > timezone.now() - LEASE
                                  and link.lease_until and link.lease_until > timezone.now()
                                  and link.last_error not in ("network", "storage"))
        message = message or ERRORS.get(link.last_error, "")
    if message:
        data["message"] = message
    return JsonResponse(data)


@sensitive_variables()
def _start(user, link):
    if link and link.state not in (State.EXPIRED, State.INVALID):
        return _status(link)
    started_at = timezone.now()
    ticket = ilink.start_login()
    current = WeChatConnection(user=user, expires_at=timezone.now() + TICKET_LIFETIME)
    current.encrypted_config = seal(current, {"ticket": ticket["qrcode"], "url": ticket["qrcode_img_content"],
                                              "host": ""}, create=True)
    try:
        with transaction.atomic():
            if not pairing_allowed(started_at):
                return _error(STALE, 409)
            if link:
                _row(link).filter(state__in=(State.EXPIRED, State.INVALID)).delete()
            current.save(force_insert=True)
    except IntegrityError:
        return _error(STALE, 409)
    return _status(current)


@sensitive_variables()
def _confirm(link, result):
    # The browser sends neither identity. A successful response from iLink is
    # the only source of both IDs. Recheck the link after the long poll.
    bot, peer = result.get("ilink_bot_id"), result.get("ilink_user_id")
    token, base = result.get("bot_token"), result.get("baseurl")
    if (not all(isinstance(v, str) and v.strip() for v in (bot, peer, token, base))
            or len(bot) > 255 or len(peer) > 255):
        return _error("微信未返回完整的身份信息，请重新扫码。", 502)
    config = seal(link, {"token": token, "base": base, "cursor": "", "bot": bot, "peer": peer})
    pending = _row(link).filter(state__in=PENDING, expires_at__gt=timezone.now(), user__is_active=True)
    try:
        with transaction.atomic():
            if not pairing_allowed(link.expires_at - TICKET_LIFETIME):
                return _error(STALE, 409)
            changed = pending.update(state=State.CONNECTED, peer_id=peer, bot_id=bot, encrypted_config=config,
                                     linked_at=timezone.now(), expires_at=None, last_error="")
    except IntegrityError:
        # Each WeChat peer and bot can belong to only one active EnGenie user.
        invalidate(pending, reason="duplicate")
    else:
        if not changed:
            return _error(STALE, 409)
    return _status(_row(link).first())


@sensitive_variables()
def _poll(link, pin=None):
    if link.state not in PENDING or not link.expires_at or link.expires_at <= timezone.now():
        return _status(link)
    if link.state == State.PIN and pin is None:
        return _status(link)
    if pin is not None and (link.state != State.PIN or not re.fullmatch(r"[A-Za-z0-9]{1,32}", pin)):
        return _error("请填写微信显示的验证码。")
    try:
        config = unseal(link)
    except InvalidBinding:
        return _broken(link)
    result = ilink.poll_login(config["ticket"], host=config["host"], pin=pin or "")
    state = result.get("status")
    if state == "confirmed":
        return _confirm(link, result)
    # Do not regress a newer poll, or undo a cancellation in another tab.
    query = _row(link).filter(state=link.state, encrypted_config=link.encrypted_config)
    message = ""
    if state == "expired":
        invalidate(query, State.EXPIRED)
    elif state in ("verify_code_blocked", "binded_redirect"):
        invalidate(query, reason="blocked" if state == "verify_code_blocked" else "bound")
    elif state == "scaned_but_redirect":
        config["host"] = result["redirect_host"]
        query.update(state=State.SCANNED, encrypted_config=seal(link, config))
    elif state in ("need_verifycode", "confirmed_but_need_verifycode"):
        query.update(state=State.PIN)
        if pin is not None:
            message = "验证码未通过，请查看微信并重试。"
    elif state in ("scaned", "scanned") or (state == "wait" and pin is not None):
        query.update(state=State.SCANNED)
    elif state != "wait":
        return _error(UNAVAILABLE, 502)
    return _status(_row(link).first(), message=message)


@login_required
@never_cache
@sensitive_post_parameters("pin")
@sensitive_variables()
@require_http_methods(["GET", "POST"])
def api(request):
    if not request.user.is_active:
        return _error("账号已停用。", 403)
    link = WeChatConnection.objects.filter(user=request.user).first()
    try:
        if request.method == "GET":
            return _status(link)
        action = request.POST.get("action", "")
        if action not in ("poll", "pin", "disconnect", "start"):
            return _error("无法识别的操作。")
        if action != "disconnect" and not enabled():
            return _error("本站未开启微信接入。", 403)
        if action == "start":
            return _start(request.user, link)
        if not link or request.POST.get("session") != link.session_key.hex:
            return _error(STALE, 409)
        if action == "disconnect":
            _row(link).delete()
            return _status()
        return _poll(link, request.POST.get("pin", "").strip() if action == "pin" else None)
    except ilink.ILinkError:
        return _error(UNAVAILABLE, 502)
    except CredentialKeyReadError:
        return _error(ERRORS["storage"], 503)
    except (ValueError, KeyError, OSError):
        return _error(ERRORS["key"], 503)
