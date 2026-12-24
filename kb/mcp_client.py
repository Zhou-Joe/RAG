"""Bounded, outbound-only MCP tool client over Streamable HTTP."""

from __future__ import annotations

import base64
import json
import re
import time

import httpx

from .feed_http import resolve_target

_CLIENT = {"name": "EnGenie", "version": "1.0"}
_SESSION_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_STATELESS = "2026-07-28"
_MAX_RESPONSE = 32 * 1024 * 1024
_MAX_CATALOG = 4 * 1024 * 1024
_MAX_SESSION = 64 * 1024 * 1024
_MAX_SECONDS = 180
_INVALID = "MCP 服务返回的响应格式无效。"
_HEADER = re.compile(r"[A-Za-z0-9!#$%&'*+.^_|~-]{1,80}")
_RESERVED = {"host", "connection", "content-length", "content-type", "cookie", "transfer-encoding",
             "proxy-authorization", "upgrade", "accept", "accept-encoding", "te", "trailer", "expect"}


class _StatelessOnly(ValueError):
    """The endpoint rejected the session handshake."""


def _reject_nonfinite(_value):
    raise ValueError(_INVALID)


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_nonfinite)
    except (ValueError, RecursionError):
        raise ValueError(_INVALID) from None


def _sse(chunks):
    """Parse event boundaries, including CRLF split between network chunks."""
    line = bytearray()
    data = []
    cr = False
    first = True
    for chunk in chunks:
        if not chunk:
            continue
        if cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        cr = chunk.endswith(b"\r")
        start = 0
        for end in re.finditer(rb"\r\n?|\n", chunk):
            line.extend(chunk[start:end.start()])
            start = end.end()
            if first:
                line = line.removeprefix(b"\xef\xbb\xbf")
                first = False
            if not line:
                if data:
                    event = b"\n".join(data)
                    data.clear()
                    if event.strip():
                        yield _json(event)
            elif line.startswith(b"data:"):
                data.append(bytes(line[5:]).removeprefix(b" "))
                if len(data) > 8192:
                    raise ValueError(_INVALID)
            line.clear()
        line.extend(chunk[start:])
    if data or line:
        raise ValueError("MCP 事件流在完整响应到达前中断。")


def _header_value(value):
    if type(value) is int and abs(value) >= 2**53:
        raise ValueError("MCP 请求头整数超出安全范围。")
    if not isinstance(value, (str, int)):
        raise ValueError("MCP 请求头仅支持字符串、整数和布尔值。")
    text = str(value).lower() if isinstance(value, bool) else str(value)
    if not (text.isascii() and text.isprintable() and text.strip() == text) or (
            text.startswith("=?base64?") and text.endswith("?=")):
        text = "=?base64?" + base64.b64encode(text.encode()).decode() + "?="
    return text


def _mirrors(schema):
    """Validate 2026 header annotations. Only static property paths are usable."""
    found = {}

    def visit(node, path):
        if isinstance(node, list):
            for child in node:
                visit(child, None)
        if not isinstance(node, dict):
            return
        if "x-mcp-header" in node:
            key = node["x-mcp-header"]
            if (not path or not isinstance(key, str) or not _HEADER.fullmatch(key)
                    or key.lower() in found or len(found) >= 32
                    or node.get("type") not in ("boolean", "integer", "string")):
                raise ValueError("无效的 MCP 请求头映射。")
            found[key.lower()] = ("Mcp-Param-" + key, path)
        for k, child in node.items():
            if k == "properties" and isinstance(child, dict) and path is not None:
                for prop, value in child.items():
                    visit(value, (*path, prop))
            else:
                visit(child, None)

    visit(schema, ())
    return list(found.values())


def _tool_data(result):
    if result.get("isError", False) is not False:
        raise ValueError("MCP 工具执行失败，请检查工具参数和访问权限。")
    if "structuredContent" in result:
        data = result["structuredContent"]
        return data if isinstance(data, (list, dict)) else {"value": data}
    content = result.get("content")
    if not isinstance(content, list):
        raise ValueError(_INVALID)
    texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"
             and isinstance(b.get("text"), str) and b["text"].strip()]
    if not texts:
        raise ValueError("MCP 工具没有返回可读取的文本或结构化数据。")
    try:
        parts = [json.loads(text, parse_constant=_reject_nonfinite) for text in texts]
    except (ValueError, RecursionError):
        return {"text": "\n".join(texts)}
    if len(parts) > 1:
        return parts
    value = parts[0]
    return value if isinstance(value, (dict, list)) else {"text": texts[0]}


class MCPClient:
    """One connection per task. Credentials never follow redirects or server-provided URLs."""

    def __init__(self, url, headers=None, allow_private=False, checkpoint=None):
        self.url = url
        self.allow_private = allow_private
        self.checkpoint = checkpoint
        self._headers = {}
        for key, value in (headers or {}).items():
            if (not isinstance(key, str) or not _HEADER.fullmatch(key)
                    or key.lower() in _RESERVED or key.lower().startswith("mcp-")
                    or not isinstance(value, str) or not re.fullmatch(r"[ -~]{1,8192}", value)
                    or value.strip() != value):
                raise ValueError("MCP 认证请求头无效。")
            self._headers[key] = value
        self._session = self._version = ""
        self._seq = 0
        self._mirrored = {}
        self._remaining = _MAX_SESSION
        self._client = None
        self.reauthorize = None

    def __enter__(self):
        self._deadline = time.monotonic() + _MAX_SECONDS
        self._next_check = 0
        self._tick()
        host, address = resolve_target(self.url, allow_private=self.allow_private)
        try:
            target = httpx.URL(self.url)
            self._pinned = target.copy_with(host=address)
            self._sni = target.raw_host.decode("ascii")
            if target.host != host:
                raise ValueError("MCP 地址不明确，请检查服务主机名。")
            self._headers.update({"Host": target.netloc.decode("ascii"), "Accept-Encoding": "identity",
                                  "Accept": "application/json, text/event-stream"})
        except (httpx.InvalidURL, UnicodeError):
            raise ValueError("MCP 地址无效。") from None
        self._client = httpx.Client(follow_redirects=False, trust_env=False)
        try:
            self._initialize()
        except BaseException:
            self.close()
            raise
        return self

    def _initialize(self):
        self._session = self._version = ""
        try:
            result = self._request("initialize", {"protocolVersion": _SESSION_VERSIONS[0],
                                                  "clientInfo": _CLIENT, "capabilities": {}})
        except _StatelessOnly:
            # Modern servers require metadata on every request and have no session handshake.
            self._version = _STATELESS
            return
        if result.get("protocolVersion") not in _SESSION_VERSIONS:
            raise ValueError("此 MCP 服务的协议版本不受支持。")
        self._version = result["protocolVersion"]
        self._request("notifications/initialized", {}, notification=True)

    def _tick(self, *, starting=False):
        # The checkpoint reads the database. Rate limit it for fragmented event streams.
        if self.checkpoint and (starting or time.monotonic() >= self._next_check):
            self.checkpoint()
            self._next_check = time.monotonic() + 1
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("MCP 采集超时，请缩小查询范围。")
        return remaining

    def _chunks(self, response, limit):
        if response.headers.get("content-encoding", "identity").lower() not in ("", "identity"):
            raise ValueError("MCP 服务需支持未压缩响应。")
        # httpx MockTransport and a few custom transports return pre-buffered JSON.
        chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
        for chunk in chunks:
            self._tick()
            limit -= len(chunk)
            self._remaining -= len(chunk)
            if min(limit, self._remaining) < 0:
                raise ValueError("MCP 返回数据过大，请缩小查询范围。")
            yield chunk

    def _result(self, response, method):
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        limit = _MAX_RESPONSE if method == "tools/call" else _MAX_CATALOG
        chunks = self._chunks(response, limit)
        if mime == "text/event-stream":
            messages = _sse(chunks)
        elif mime == "application/json":
            messages = [_json(b"".join(chunks))]
        else:
            raise ValueError("MCP 地址未返回 JSON 或 SSE，请检查 Streamable HTTP 地址。")
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                raise ValueError(_INVALID)
            if "method" in msg and "id" not in msg:
                continue
            if type(msg.get("id")) is not int or msg["id"] != self._seq or "method" in msg:
                raise ValueError(_INVALID)
            if "error" in msg:
                err = msg["error"]
                code = err.get("code") if isinstance(err, dict) else None
                if method == "initialize" and code in (-32601, -32020, -32022):
                    raise _StatelessOnly()
                if code == -32602:
                    raise ValueError("MCP 工具参数无效，请检查输入结构。")
                raise ValueError("MCP 服务拒绝请求，请检查工具、协议版本和访问权限。")
            result = msg.get("result")
            if not isinstance(result, dict):
                raise ValueError(_INVALID)
            if result.get("resultType", "complete") != "complete" or "inputRequests" in result:
                raise ValueError("该 MCP 操作需要额外交互，无法自动采集。")
            return result
        raise ValueError("MCP 服务未返回完整的请求结果。")

    def _request(self, method, params, *, notification=False):
        if self._client is None:
            raise ValueError("MCP 连接已关闭。")
        headers = {**self._headers, "Content-Type": "application/json"}
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        if self._session:
            headers["MCP-Session-Id"] = self._session
        if self._version == _STATELESS:
            params = {**params, "_meta": {"io.modelcontextprotocol/protocolVersion": _STATELESS,
                                          "io.modelcontextprotocol/clientInfo": _CLIENT,
                                          "io.modelcontextprotocol/clientCapabilities": {}}}
            headers["Mcp-Method"] = method
            if method == "tools/call":
                headers["Mcp-Name"] = _header_value(params["name"])
                for key, path in self._mirrored.get(params["name"], ()):
                    value = params["arguments"]
                    for part in path:
                        value = value.get(part) if isinstance(value, dict) else None
                    if value is not None:
                        headers[key] = _header_value(value)
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            self._seq += 1
            body["id"] = self._seq
        try:
            raw = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise ValueError("MCP 调用参数必须是有效的 JSON。") from None
        if len(raw) > 1024 * 1024 or sum(len(s) for s in headers.values()) > 32768:
            raise ValueError("MCP 调用参数过大。")
        remaining = self._tick(starting=True)
        timeout = httpx.Timeout(min(30, remaining), connect=min(5, remaining))
        try:
            self._client.cookies.clear()
            with self._client.stream("POST", self._pinned, headers=headers, content=raw, timeout=timeout,
                                     extensions={"sni_hostname": self._sni}) as response:
                code = response.status_code
                if method == "initialize" and code in (400, 404, 405):
                    raise _StatelessOnly()
                if code == 401 and self.reauthorize:
                    refresh, self.reauthorize = self.reauthorize, None
                    response.close()
                    self._headers["Authorization"] = refresh()
                    return self._request(method, body["params"], notification=notification)
                if code in (401, 403):
                    raise ValueError(f"MCP 认证失败或权限不足（HTTP {code}）。")
                if code == 404 and self._session:
                    raise ValueError("MCP 会话已过期，请重新运行采集。")
                if notification and code in (200, 202, 204):
                    return
                if code != 200:
                    raise ValueError(f"MCP 服务返回 HTTP {code}，请检查连接设置。")
                result = self._result(response, method)
                if method == "initialize" and "mcp-session-id" in response.headers:
                    session = response.headers["mcp-session-id"]
                    if not re.fullmatch(r"[!-~]{1,2048}", session):
                        raise ValueError("MCP 服务返回无效的会话标识。")
                    self._session = session
                return result
        except httpx.HTTPError:
            raise ValueError("MCP 服务连接失败或超时。") from None

    def list_tools(self):
        tools, names, cursors = [], set(), set()
        params = {}
        initial = self._remaining
        self._mirrored = {}
        for _ in range(32):
            result = self._request("tools/list", params)
            if not isinstance(result.get("tools"), list):
                raise ValueError(_INVALID)
            if initial - self._remaining > _MAX_CATALOG or len(names) + len(result["tools"]) > 2000:
                raise ValueError("MCP 工具清单过大。")
            for tool in result["tools"]:
                if not isinstance(tool, dict):
                    raise ValueError(_INVALID)
                name = tool.get("name")
                if not isinstance(name, str) or not 1 <= len(name) <= 256 or not name.isprintable() or name in names:
                    raise ValueError("MCP 工具名称无效或重复。")
                names.add(name)
                schema = tool.get("inputSchema")
                if (not isinstance(schema, dict) or not isinstance(schema.get("properties", {}), dict)
                        or not isinstance(schema.get("required", []), list)
                        or any(not isinstance(prop, str) for prop in schema.get("required", []))):
                    continue
                if self._version == _STATELESS:
                    try:
                        self._mirrored[name] = _mirrors(tool["inputSchema"])
                    except (ValueError, RecursionError):
                        continue
                tools.append(tool)
            cursor = result.get("nextCursor")
            if cursor is None or cursor == "":
                return tools
            if not isinstance(cursor, str) or len(cursor) > 8192 or cursor in cursors:
                raise ValueError("MCP 工具清单分页游标无效或重复。")
            cursors.add(cursor)
            params = {"cursor": cursor}
        raise ValueError("MCP 工具清单页数过多。")

    def call_tool(self, name, arguments):
        if (not isinstance(name, str) or not 1 <= len(name) <= 256 or not name.isprintable()
                or not isinstance(arguments, dict)):
            raise ValueError("请填写 MCP 工具名称和参数对象。")
        return _tool_data(self._request("tools/call", {"name": name, "arguments": arguments}))

    def close(self):
        if self._client is not None:
            try:
                if self._session:
                    self._client.cookies.clear()
                    headers = {**self._headers, "MCP-Session-Id": self._session, "MCP-Protocol-Version": self._version}
                    with self._client.stream("DELETE", self._pinned, headers=headers, timeout=3,
                                             extensions={"sni_hostname": self._sni}):
                        pass
            except httpx.HTTPError:
                pass  # Optional session cleanup must not turn a successful collection into a failed run.
            finally:
                self._client.close()
                self._client = None

    def __exit__(self, *args):
        self.close()
