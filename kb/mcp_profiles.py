"""Personal MCP endpoints. Keep bearer tokens out of task specs, model prompts and previews."""
import re
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.fernet import InvalidToken
from django.db import IntegrityError, transaction
from django.views.decorators.debug import sensitive_variables

from . import access
from .feed_credentials import _cipher
from .feed_protocol import validate_url
from .models import PersonalMCPConnection

UNAVAILABLE = "MCP 连接不可用，请检查个人设置和访问权限。"
INVALID_URL = "请填写有效的 MCP 地址，不能包含登录信息、查询参数或片段。"
TOOL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def connections_for(user):
    if not access.can_use_kbs(user):
        return PersonalMCPConnection.objects.none()
    rows = PersonalMCPConnection.objects.filter(user=user, user__is_active=True)
    if not access.is_global_admin(user):
        rows = rows.filter(allow_private=False)
    return rows.order_by("name")


def source_metadata(user, pk, spec):
    if not pk:
        return {}
    name = connections_for(user).filter(pk=pk).values_list("name", flat=True).first()
    steps = spec.get("mcp", {}).get("steps", [])
    return {"mcp_connection": str(pk), "mcp_name": name or "",
            "mcp_tools": list(dict.fromkeys(step["tool"] for step in steps))}


def _identifier(pk):
    try:
        return UUID(str(pk))
    except ValueError:
        raise ValueError(UNAVAILABLE) from None


def connection_for(user, pk):
    row = connections_for(user).filter(pk=_identifier(pk)).select_related("user", "oauth").first()
    if not row or (row.allow_private and not access.is_global_admin(row.user)):
        raise ValueError(UNAVAILABLE)
    _validate_url(row.url, bool(row.encrypted_token) or hasattr(row, "oauth"))
    return row


def _validate_url(url, authenticated):
    try:
        validate_url(url)
        parts = urlsplit(url)
    except ValueError:
        raise ValueError(INVALID_URL) from None
    if (parts.username is not None or any(c in url for c in ("?", "#", "\\"))
            or any(c.isspace() or not c.isprintable() for c in url)):
        raise ValueError(INVALID_URL)
    if authenticated and parts.scheme != "https":
        raise ValueError("使用 Bearer 令牌时，MCP 地址必须使用 HTTPS。")


@sensitive_variables()
def connection_headers(connection):
    _validate_url(connection.url, bool(connection.encrypted_token) or hasattr(connection, "oauth"))
    if getattr(connection, "oauth", None):
        from .mcp_oauth import access_token
        return {"Authorization": "Bearer " + access_token(connection.oauth, connection.url)}
    if not connection.encrypted_token:
        return {}
    try:
        token = _cipher().decrypt(connection.encrypted_token.encode()).decode()
    except (ValueError, InvalidToken):
        raise ValueError("MCP 令牌无法解密，请在个人设置中重新填写。") from None
    return {"Authorization": "Bearer " + token}


def tool_allowed(tool):
    """An owner must separately approve every tool, including ones with no annotations."""
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not TOOL_NAME.fullmatch(tool["name"]):
        return False
    hints = tool.get("annotations", {})
    return (isinstance(hints, dict) and hints.get("destructiveHint", False) is False
            and hints.get("readOnlyHint", True) is True)


@sensitive_variables()
def _discover(url, token, allow_private, grant=None):
    from .mcp_client import MCPClient
    from .mcp_oauth import EXPIRED, attach_refresh

    headers = {"Authorization": "Bearer " + token} if token else {}
    redact = [token] if token else []
    try:
        client = MCPClient(url, headers=headers, allow_private=allow_private)
        attach_refresh(client, grant, url, token, redact.append)
        with client as active:
            tools = active.list_tools()
    except (OSError, ValueError) as exc:
        # Never reflect arbitrary server error text or response data back to the profile.
        if grant and str(exc) == EXPIRED:
            raise ValueError(EXPIRED) from None
        raise ValueError("无法读取 MCP 工具列表，请检查服务地址、令牌和网络权限。") from None
    approved = {}
    for tool in tools:
        if not tool_allowed(tool):
            continue
        name = tool["name"]
        description = tool.get("description")
        if not isinstance(description, str):
            description = ""
        if any(token == name or (len(token) >= 8 and token in name) for token in redact):
            continue
        for token in redact:
            description = description.replace(token, "[REDACTED]")
        if name in approved:
            raise ValueError("MCP 服务返回了重复的工具名称。")
        approved[name] = {"name": name, "description": description[:240],
                          "read_only": (tool.get("annotations") or {}).get("readOnlyHint") is True}
    if not approved:
        raise ValueError("该 MCP 服务未提供可选的只读工具。")
    return approved


@sensitive_variables()
def manage(user, post, *, session=None):
    """Discover on the chosen host and validate the allowlist again on save."""
    if not access.can_use_kbs(user):
        raise ValueError(UNAVAILABLE)
    action, pk = post.get("action"), post.get("connection_id")
    if action == "delete":
        removed, _ = PersonalMCPConnection.objects.filter(user=user, pk=_identifier(pk)).delete()
        if not removed:
            raise ValueError(UNAVAILABLE)
        return {"message": "MCP 连接已删除。"}
    if action not in ("discover", "save"):
        raise ValueError("未知操作。")
    current = connection_for(user, pk) if pk else None
    url = post.get("url", "").strip()
    if current and url != current.url:
        raise ValueError("更换服务器地址时，请新建 MCP 连接。")
    private = post.get("allow_private") == "on"
    if private and not access.is_global_admin(user):
        raise ValueError(UNAVAILABLE)
    token = post.get("mcp_token", "").strip()
    clear = post.get("clear_token") == "on"
    if token and clear:
        raise ValueError("请选择更新或移除令牌。")
    if token and not re.fullmatch(r"[!-~]{1,8000}", token):
        raise ValueError("请填写有效的 Bearer 令牌。")
    keep = current and current.encrypted_token and not token and not clear
    grant = getattr(current, "oauth", None)
    pending = post.get("oauth_grant")
    if post.get("mcp_auth") == "oauth" and not (grant or pending):
        raise ValueError("请先登录并授权。")
    if pending or grant:
        from . import mcp_oauth
        if token or clear:
            raise ValueError("OAuth 授权不能同时使用手动令牌。")
        if pending:
            grant = mcp_oauth.verified(user, session, pending, url, private, current)
        elif current.allow_private != private:
            raise ValueError("更改内网访问权限后，请重新授权。")
        token = mcp_oauth.access_token(grant, url)
        keep = False
    _validate_url(url, bool(token or keep))
    if keep:
        token = connection_headers(current)["Authorization"].removeprefix("Bearer ")
    name = post.get("name", "").strip()
    if action == "save" and (not name or not name.isprintable() or len(name) > 80):
        raise ValueError("请填写不超过 80 个字符的连接名称。")
    tools = _discover(url, token, private, grant)
    if action == "discover":
        return {"tools": list(tools.values())}

    allowed = sorted(set(post.getlist("tools")))
    if not allowed or not set(allowed).issubset(tools):
        raise ValueError("请重新读取工具列表，并选择至少一个可用的只读工具。")
    if any(not tools[key]["read_only"] for key in allowed) and post.get("confirm_readonly") != "on":
        raise ValueError("请确认所选工具只读取数据。")
    encrypted = current.encrypted_token if keep else ""
    if token and not keep and not grant:
        encrypted = _cipher(create=True).encrypt(token.encode()).decode()
    fields = dict(name=name, encrypted_token=encrypted, allow_private=private, allowed_tools=allowed)
    try:
        with transaction.atomic():
            if current:
                row = PersonalMCPConnection.objects.select_for_update().filter(user=user, pk=current.pk).first()
                if not row or row.updated_at != current.updated_at or row.url != url:
                    raise ValueError("连接已更新，请刷新后重试。")
                for key, value in fields.items():
                    setattr(row, key, value)
                row.save(update_fields=[*fields, "updated_at"])
            else:
                row = PersonalMCPConnection.objects.create(user=user, url=url, **fields)
            if pending:
                mcp_oauth.link(grant, row)
    except IntegrityError:
        raise ValueError("该连接名称已存在，请换一个名称。") from None
    return {"message": "MCP 连接已保存。",
            "connection": {"id": str(row.pk), "name": row.name, "tools": row.allowed_tools}}
