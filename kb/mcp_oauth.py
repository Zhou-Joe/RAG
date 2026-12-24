"""Browser authorization for remote MCP servers. Only the selected resource receives a bearer token."""
import base64
import hashlib
import json
import re
import secrets
import time
from datetime import timedelta
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import httpx
from cryptography.fernet import InvalidToken
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables

from . import access
from .feed_credentials import _cipher
from .feed_http import resolve_target
from .mcp_profiles import _validate_url, connection_for
from .models import MCPOAuthGrant

EXPIRED = "OAuth 授权已失效，请重新授权。"
INVALID = "MCP 服务的 OAuth 授权配置无效。"
NETWORK = "无法连接 OAuth 服务，请检查地址和网络后重试。"
FAILED = "OAuth 授权未完成，请重新授权。"
METHODS = ("none", "client_secret_basic", "client_secret_post")


def _url(value):
    if not isinstance(value, str) or not value.startswith("https://"):
        raise ValueError("OAuth 仅支持 HTTPS 服务地址。")
    _validate_url(value, True)
    return value


def _origin(url):
    parts = urlsplit(_url(url))
    return "https://" + parts.netloc.lower()


@sensitive_variables()
def _request(url, *, private=False, payload=None, data=None, auth=None, optional=False):
    """Pin every outbound request independently, including issuer-supplied endpoints."""
    host, ip = resolve_target(_url(url), allow_private=private)
    try:
        target = httpx.URL(url)
        if target.host != host:
            raise ValueError(INVALID)
        headers = {"Host": target.netloc.decode("ascii"), "Accept": "application/json", "Accept-Encoding": "identity"}
        method = "GET" if payload is None and data is None else "POST"
        with httpx.Client(follow_redirects=False, trust_env=False, timeout=httpx.Timeout(12, connect=5)) as client:
            with client.stream(method, target.copy_with(host=ip), headers=headers, json=payload, data=data, auth=auth,
                               extensions={"sni_hostname": target.raw_host.decode("ascii")}) as response:
                if optional and response.status_code in (404, 405):
                    return None
                if response.status_code not in (200, 201):
                    if data and response.status_code in (400, 401, 403):
                        raise ValueError(EXPIRED)
                    raise ValueError(f"OAuth 服务请求失败（HTTP {response.status_code}）。")
                raw = bytearray()
                start = time.monotonic()
                for chunk in ([response.content] if response.is_stream_consumed else response.iter_raw()):
                    if len(raw) + len(chunk) > 256 * 1024 or time.monotonic() - start > 15:
                        raise ValueError(INVALID)
                    raw.extend(chunk)
        result = json.loads(raw)
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError(NETWORK) from None
    if not isinstance(result, dict):
        raise ValueError(INVALID)
    return result


def discover(resource, private=False):
    """RFC 9728 path-specific resource metadata and RFC 8414/OIDC issuer discovery."""
    origin = _origin(resource)
    path = urlsplit(resource).path.rstrip("/")
    for suffix in dict.fromkeys([path, ""]):
        info = _request(origin + "/.well-known/oauth-protected-resource" + suffix, private=private, optional=True)
        if info is not None:
            break
    if not info or info.get("resource") != resource:
        raise ValueError("未找到与该 MCP 地址匹配的 OAuth 资源声明。")
    servers = info.get("authorization_servers")
    if not isinstance(servers, list) or not servers:
        raise ValueError(INVALID)
    issuer = _url(servers[0])
    base = _origin(issuer)
    path = urlsplit(issuer).path.rstrip("/")
    private = private and origin == base
    candidates = [base + "/.well-known/oauth-authorization-server" + path,
                  base + "/.well-known/openid-configuration" + path,
                  issuer.rstrip("/") + "/.well-known/openid-configuration"]
    for url in dict.fromkeys(candidates):
        meta = _request(url, private=private, optional=True)
        if meta is not None:
            break
    if not meta or meta.get("issuer") != issuer:
        raise ValueError(INVALID)
    methods = meta.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise ValueError("该服务未声明支持 PKCE S256。")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        if key == "registration_endpoint" and not meta.get(key):
            continue
        if _origin(meta.get(key)) != base:
            raise ValueError("OAuth 端点必须与授权服务器同源。")
    return meta, private


def _seal(data):
    return _cipher(create=True).encrypt(json.dumps(data).encode()).decode()


def _open(row):
    try:
        data = json.loads(_cipher().decrypt(row.encrypted.encode()))
    except (InvalidToken, json.JSONDecodeError):
        raise ValueError(EXPIRED) from None
    if data["owner"] != row.user_id:
        raise ValueError(EXPIRED)
    return data


def _digest(value):
    return salted_hmac("engenie.mcp.oauth", value, algorithm="sha256").hexdigest()


def _session(user, key):
    if not key or not user.is_active or not access.can_use_kbs(user):
        raise ValueError(EXPIRED)
    return _digest(key)


def _client(meta, private, callback, post):
    methods = meta.get("token_endpoint_auth_methods_supported", ["none"])
    if not isinstance(methods, list):
        raise ValueError(INVALID)
    client_id = post.get("oauth_client_id", "").strip()
    if client_id:
        client = {"client_id": client_id, "token_endpoint_auth_method": "none"}
    else:
        if not meta.get("registration_endpoint"):
            raise ValueError("该服务没有动态注册入口，请填写预注册的公共客户端 ID。")
        method = next((m for m in METHODS if m in methods), None)
        if not method:
            raise ValueError(INVALID)
        supported = meta.get("grant_types_supported", ["authorization_code", "refresh_token"])
        if not isinstance(supported, list) or "authorization_code" not in supported:
            raise ValueError(INVALID)
        grants = ["authorization_code"]
        if "refresh_token" in supported:
            grants.append("refresh_token")
        client = _request(meta["registration_endpoint"], private=private, payload={
            "client_name": "EnGenie", "redirect_uris": [callback], "grant_types": grants,
            "response_types": ["code"], "token_endpoint_auth_method": method})
        client.setdefault("token_endpoint_auth_method", method)
    method = client["token_endpoint_auth_method"]
    ident, secret = client.get("client_id"), client.get("client_secret", "")
    if (method not in METHODS or method not in methods
            or not isinstance(ident, str) or not re.fullmatch(r"[!-~]{1,1024}", ident)
            or method != "none" and (not isinstance(secret, str) or not re.fullmatch(r"[!-~]{1,4096}", secret))):
        raise ValueError(INVALID)
    return {"client_id": ident, "method": method, "secret": secret if method != "none" else ""}


def discard_expired():
    expired = MCPOAuthGrant.objects.filter(connection=None, expires_at__lte=timezone.now())
    if expired.exists():
        expired.delete()


@sensitive_variables()
def start(user, session, post, callback):
    session_digest = _session(user, session)
    parts = urlsplit(callback)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("请通过 HTTPS 或本机 localhost、127.0.0.1 打开 EnGenie 后再授权。")
    url = _url(post.get("url", "").strip())
    private = post.get("allow_private") == "on"
    if private and not access.is_global_admin(user):
        raise ValueError(EXPIRED)
    connection = connection_for(user, post["connection_id"]) if post.get("connection_id") else None
    if connection and url != connection.url:
        raise ValueError(EXPIRED)
    scope = post.get("oauth_scope", "").strip()
    if scope and not re.fullmatch(r'[\x21\x23-\x5b\x5d-\x7e]+(?: [\x21\x23-\x5b\x5d-\x7e]+)*', scope):
        raise ValueError("请用空格分隔 OAuth 权限。")
    if len(scope) > 1024 or post.get("mcp_token"):
        raise ValueError(INVALID)
    discard_expired()
    meta, private_auth = discover(url, private)
    client = _client(meta, private_auth, callback, post)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(32)
    values = {**client, "owner": user.pk, "resource": url, "private": private, "private_auth": private_auth,
              "issuer": meta["issuer"], "endpoint": meta["token_endpoint"], "callback": callback,
              "target": str(connection.pk) if connection else "", "revision": connection.updated_at.isoformat() if connection else "",
              "verifier": verifier}
    row = MCPOAuthGrant.objects.create(
        user=user, session_digest=session_digest, state_digest=_digest(state),
        encrypted=_seal(values), expires_at=timezone.now() + timedelta(minutes=10))
    params = {"client_id": client["client_id"], "response_type": "code", "redirect_uri": callback,
              "resource": url, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"}
    if scope:
        params["scope"] = scope
    return {"grant": str(row.pk), "authorize": meta["authorization_endpoint"] + "?" + urlencode(params)}


@sensitive_variables()
def _exchange(values, **params):
    data = {"resource": values["resource"], **params}
    auth = None
    if values["method"] == "client_secret_basic":
        auth = (values["client_id"], values["secret"])
    else:
        data["client_id"] = values["client_id"]
        if values["method"] == "client_secret_post":
            data["client_secret"] = values["secret"]
    reply = _request(values["endpoint"], private=values["private_auth"], data=data, auth=auth)
    token = reply.get("access_token")
    refresh = reply.get("refresh_token", values.get("refresh", ""))
    ttl = reply.get("expires_in")
    if (not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,8000}", token)
            or str(reply.get("token_type", "Bearer")).lower() != "bearer"
            or not isinstance(refresh, str) or len(refresh) > 16384
            or ttl is not None and not re.fullmatch("[0-9]{1,10}", str(ttl))):
        raise ValueError(FAILED)
    lifetime = int(ttl) if ttl is not None else None
    if lifetime == 0:
        raise ValueError(EXPIRED)
    return {**values, "access": token, "refresh": refresh,
            "expiry": time.time() + lifetime if lifetime else None,
            "skew": min(60, lifetime / 5) if lifetime and refresh else 0}


def _pending(user, session):
    return MCPOAuthGrant.objects.filter(user=user, session_digest=_session(user, session),
                                        connection=None, expires_at__gt=timezone.now())


@sensitive_variables()
def callback(user, session, query, redirect_uri):
    state = query.get("state", "")
    if not state or len(query.getlist("state")) != 1:
        raise ValueError(EXPIRED)
    pending = _pending(user, session).filter(state_digest=_digest(state), status="waiting")
    row = pending.first()
    if not row or not pending.update(status="exchanging", state_digest=""):
        raise ValueError(EXPIRED)
    result = MCPOAuthGrant.objects.filter(pk=row.pk, status="exchanging")
    try:
        values = _open(row)
        if (values["callback"] != redirect_uri or len(query.getlist("iss")) > 1
                or query.get("iss", values["issuer"]) != values["issuer"]
                or "error" in query or len(query.getlist("code")) != 1 or not 1 <= len(query["code"]) <= 8192
                or values["private"] and not access.is_global_admin(user)):
            raise ValueError(FAILED)
        creds = _exchange(values, grant_type="authorization_code", redirect_uri=redirect_uri,
                          code=query["code"], code_verifier=values.pop("verifier"))
        if not result.update(status="ready", encrypted=_seal(creds)):
            raise ValueError(EXPIRED)
    except ValueError:
        result.update(status="failed", encrypted="")
        raise ValueError(FAILED) from None


def pending(user, session, key):
    try:
        row = _pending(user, session).filter(pk=UUID(str(key))).first()
    except ValueError:
        row = None
    if not row or row.status == "failed":
        raise ValueError(EXPIRED)
    return row


def verified(user, session, key, url, private, connection):
    row = pending(user, session, key)
    data = _open(row)
    if (row.status != "ready" or data["resource"] != url or data["private"] != private
            or data["target"] != (str(connection.pk) if connection else "")
            or connection and data["revision"] != connection.updated_at.isoformat()):
        raise ValueError(EXPIRED)
    return row


def link(grant, connection):
    """Consume the grant in the same transaction as the selected tools."""
    MCPOAuthGrant.objects.filter(connection=connection).delete()
    if not MCPOAuthGrant.objects.filter(pk=grant.pk, user=connection.user, status="ready", connection=None,
                                        expires_at__gt=timezone.now()).update(
            status="linked", connection=connection, state_digest="", session_digest="", expires_at=None):
        raise ValueError(EXPIRED)


@sensitive_variables()
def access_token(grant, url, *, rejected=None):
    """Lease refresh across web and scheduler workers without locking the database over HTTP."""
    valid = MCPOAuthGrant.objects.filter(pk=grant.pk, status=grant.status, user_id=grant.user_id,
                                         user__is_active=True, connection_id=grant.connection_id)
    if grant.connection_id:
        valid = valid.filter(connection__user_id=grant.user_id, connection__url=url)
    else:
        valid = valid.filter(expires_at__gt=timezone.now(), status="ready")
    deadline = time.monotonic() + 20
    while True:
        current = valid.first()
        if not current:
            raise ValueError(EXPIRED)
        values = _open(current)
        if values["resource"] != url or values["private"] and not access.is_global_admin(current.user):
            raise ValueError(EXPIRED)
        expiry = values.get("expiry")
        if rejected is not None:
            if rejected != values["access"]:
                return values["access"]
        elif not expiry or expiry > time.time() + values["skew"]:
            return values["access"]
        if not values["refresh"]:
            raise ValueError(EXPIRED)
        now = timezone.now()
        lease = now + timedelta(seconds=45)
        available = valid.filter(Q(refresh_until=None) | Q(refresh_until__lte=now), encrypted=current.encrypted)
        if available.update(refresh_until=lease):
            break
        if time.monotonic() >= deadline:
            raise ValueError("OAuth 令牌正在续期，请稍后重试。")
        time.sleep(.15)
    owned = valid.filter(refresh_until=lease, encrypted=current.encrypted)
    try:
        updated = _exchange(values, grant_type="refresh_token", refresh_token=values["refresh"])
        if not owned.update(encrypted=_seal(updated), refresh_until=None):
            raise ValueError(EXPIRED)
        return updated["access"]
    finally:
        owned.update(refresh_until=None)


def attach_refresh(client, grant, url, token, redact):
    """Retain both tokens for redaction if the server rejects a still-current access token."""
    if grant is not None:
        def retry():
            new = access_token(grant, url, rejected=token)
            redact(new)
            return "Bearer " + new
        client.reauthorize = retry
