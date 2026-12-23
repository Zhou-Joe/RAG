"""WeChat ClawBot text transport. No persistent account state or implicit retries.

Wire format follows Tencent/openclaw-weixin (src/auth/login-qr.ts and src/api).
Treat QR handles, PINs, access tokens, message cursors and context tokens as credentials.
"""
import asyncio
import base64
import json
import logging
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlsplit

import httpx
from django.views.decorators.debug import sensitive_variables

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
_API_HOSTS = {"ilinkai.weixin.qq.com", "ilinkai.wechat.com"}
_QR_HOSTS = _API_HOSTS | {"liteapp.weixin.qq.com", "liteapp.wechat.com"}
_AGENT = "EnGenie/1.0"
# Protocol compatibility version (0x00MMNNPP), independent of our own agent identity.
_BASE_INFO = {"channel_version": "3.0.0", "bot_agent": _AGENT}
_MAX_RESPONSE = 2 * 1024 * 1024
_BAD_RESPONSE = "微信返回的数据无效，请重试。"
_NETWORK_ERROR = "暂时无法连接微信，请稍后重试。"
_EXPIRED = "微信连接已失效，请重新扫码。"


class ILinkError(Exception):
    """Only fixed, user-safe messages may leave the transport."""


class SessionExpired(ILinkError):
    """The bot token is no longer usable."""


class ContextRejected(ILinkError):
    """iLink explicitly refused the reply context without accepting the message."""


# httpx logs full query strings (including verify_code) at INFO. Do not change
# logging levels in a web or worker process shared with other requests.
_private = ContextVar("wechat_ilink_request", default=False)


def _public_log(record):
    return not _private.get()


for _logger in ("httpx", "httpcore.http11", "httpcore.http_proxy", "httpcore.connection"):
    logging.getLogger(_logger).addFilter(_public_log)


@contextmanager
def _private_request():
    mark = _private.set(True)
    try:
        yield
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, ImportError, RecursionError, TimeoutError):
        raise ILinkError(_NETWORK_ERROR) from None
    finally:
        _private.reset(mark)


def _base(value, *, redirect=False):
    # Neither a QR regional handoff nor a stored address may choose an arbitrary
    # destination for credentials. Only accept bare hosts for QR handoffs.
    if isinstance(value, str):
        for host in _API_HOSTS:
            origin = "https://" + host
            if value.lower() in (origin, origin + "/") or (redirect and value.lower() == host):
                return origin
    raise ILinkError("微信服务地址无效，请重新扫码。")


def _required(value):
    if not isinstance(value, str) or not value.strip():
        raise ILinkError(_BAD_RESPONSE)
    return value


@sensitive_variables()
def _headers(token=None, *, post=True):
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(3 << 16),
               "User-Agent": _AGENT, "Accept-Encoding": "identity"}
    if post:
        uin = str(secrets.randbits(32)).encode("ascii")
        headers.update({"AuthorizationType": "ilink_bot_token", "Content-Type": "application/json",
                        "X-WECHAT-UIN": base64.b64encode(uin).decode("ascii")})
    if token is not None:
        if not re.fullmatch(r"[\x21-\x7e]+", _required(token)):
            raise SessionExpired(_EXPIRED)
        headers["Authorization"] = "Bearer " + token
    return headers


def _status(response):
    if response.status_code == 401:
        raise SessionExpired(_EXPIRED)
    if not response.is_success:  # In particular never follow redirects carrying a PIN or bearer token.
        raise ILinkError(_NETWORK_ERROR)


@sensitive_variables()
def _decode(body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise ILinkError(_BAD_RESPONSE) from None
    if not isinstance(data, dict):
        raise ILinkError(_BAD_RESPONSE)
    codes = (data.get("ret", 0), data.get("errcode", 0))
    if any(code in (-14, "-14") for code in codes):
        raise SessionExpired(_EXPIRED)
    if any(code in (-2, "-2") for code in codes):
        raise ContextRejected("微信未接受当前会话，请重新私信 ClawBot。")
    if any(code not in (0, "0") for code in codes):
        raise ILinkError("微信未完成请求，请稍后重试。")
    return data


@sensitive_variables()
def _request(url, *, params=None, body=None, token=None):
    post = body is not None
    timeout = httpx.Timeout(15 if post else 12, connect=5)
    with _private_request(), httpx.Client(timeout=timeout, follow_redirects=False) as client:
        try:
            with client.stream("POST" if post else "GET", url, params=params, json=body,
                               headers=_headers(token, post=post)) as response:
                _status(response)
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > _MAX_RESPONSE:
                        raise ILinkError(_BAD_RESPONSE)
                return _decode(raw)
        except httpx.ReadTimeout:
            if not post:
                return {"status": "wait"}  # QR status is long-polled.
            raise


@sensitive_variables()
def start_login():
    """Request a self-bind QR. Never disclose other users' local tokens."""
    data = _request(DEFAULT_BASE_URL + "/ilink/bot/get_bot_qrcode",
                    params={"bot_type": "3"}, body={"local_token_list": []})
    content = _required(data.get("qrcode_img_content"))
    try:
        qr = urlsplit(content)
    except ValueError:
        raise ILinkError(_BAD_RESPONSE) from None
    if (qr.scheme != "https" or qr.netloc.lower() not in _QR_HOSTS or len(content) > 2000
            or any(ord(ch) < 33 or ch == "\\" for ch in content)):
        raise ILinkError(_BAD_RESPONSE)
    return {"qrcode": _required(data.get("qrcode")), "qrcode_img_content": content}


@sensitive_variables()
def poll_login(qrcode, *, host="", pin=""):
    base = _base(host or DEFAULT_BASE_URL, redirect=True)
    params = {"qrcode": _required(qrcode)}
    if pin:
        if not isinstance(pin, str) or not re.fullmatch(r"[a-zA-Z0-9]{1,32}", pin):
            raise ILinkError("请检查微信显示的验证码。")
        params["verify_code"] = pin
    data = _request(base + "/ilink/bot/get_qrcode_status", params=params)
    status = data.get("status")
    if status in ("need_verifycode", "confirmed_but_need_verifycode"):
        return {"status": "need_verifycode"}
    if status == "scaned_but_redirect":
        target = _base(data.get("redirect_host"), redirect=True)
        return {"status": status, "redirect_host": urlsplit(target).hostname}
    if status == "confirmed":
        return {"status": status, "bot_token": _required(data.get("bot_token")),
                "ilink_bot_id": _required(data.get("ilink_bot_id")),
                "ilink_user_id": _required(data.get("ilink_user_id")),
                "baseurl": _base(data.get("baseurl") or base)}
    if status in ("wait", "scaned", "expired", "verify_code_blocked", "binded_redirect"):
        return {"status": status}
    raise ILinkError(_BAD_RESPONSE)


def updates_client():
    """Reusable long-poll connection pool. Only the worker owns this client's lifecycle."""
    return httpx.AsyncClient(timeout=httpx.Timeout(35, connect=5, write=10, pool=5), follow_redirects=False,
                             limits=httpx.Limits(max_connections=None, max_keepalive_connections=20))


@sensitive_variables()
async def get_updates(token, base_url, cursor, *, client=None):
    """Read a batch, preserving the last committed cursor on an idle long poll."""
    with _private_request():
        if client is None:
            async with updates_client() as pool:
                return await get_updates(token, base_url, cursor, client=pool)
        # A standalone Request bypasses the shared client's cookie jar and default headers.
        request = httpx.Request("POST", _base(base_url) + "/ilink/bot/getupdates",
                                headers=_headers(_required(token)),
                                json={"get_updates_buf": cursor, "base_info": _BASE_INFO})
        try:
            async with asyncio.timeout(45):
                response = await client.send(request, stream=True, follow_redirects=False)
                try:
                    _status(response)
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk)
                        if len(raw) > _MAX_RESPONSE:
                            raise ILinkError(_BAD_RESPONSE)
                finally:
                    await response.aclose()
        except httpx.ReadTimeout:
            return {"ret": 0, "msgs": [], "get_updates_buf": cursor}
        data = _decode(raw)
        data.setdefault("msgs", [])
        data.setdefault("get_updates_buf", cursor)
        if not isinstance(data["msgs"], list) or not isinstance(data["get_updates_buf"], str):
            raise ILinkError(_BAD_RESPONSE)
        return data


@sensitive_variables()
def send_text(token, base_url, user_id, context_token, text, client_id):
    """Send exactly one direct reply using the context of its inbound question."""
    message = {"from_user_id": "", "to_user_id": _required(user_id), "client_id": _required(client_id),
               "message_type": 2, "message_state": 2, "context_token": _required(context_token),
               "item_list": [{"type": 1, "text_item": {"text": _required(text)}}]}
    return _request(_base(base_url) + "/ilink/bot/sendmessage", token=_required(token),
                    body={"msg": message, "base_info": _BASE_INFO})
