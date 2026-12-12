"""The transport tests exercise actual HTTPX requests against an in-process MCP service."""
import json
from unittest.mock import Mock, patch

import httpx
from django.test import SimpleTestCase

from kb.mcp_client import MCPClient

URL = "https://mcp.example.org:8344/tools"
TOOL = {"name": "list_orders", "inputSchema": {"type": "object"},
        "annotations": {"readOnlyHint": True}, "description": "List orders"}
SECRET = "DO-NOT-LEAK-THIS"


def success(req, result, headers=None):
    return httpx.Response(200, headers=headers, json={"jsonrpc": "2.0", "id": req["id"], "result": result})


class _Stream(httpx.SyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks
        raise AssertionError("client did not stop after receiving the result")


class MCPClientTests(SimpleTestCase):
    def setUp(self):
        self.requests = []
        self.sequence = []
        self.version = "2025-06-18"
        transport = httpx.MockTransport(self._remote)
        client = httpx.Client
        self.opened = self.enterContext(patch("kb.mcp_client.httpx.Client", side_effect=lambda **opts: client(
            transport=transport, **opts)))
        self.resolved = self.enterContext(patch("kb.mcp_client.resolve_target",
                                               return_value=("mcp.example.org", "192.0.2.12")))
        self.client = MCPClient(URL, headers={"Authorization": f"Bearer {SECRET}"}, allow_private=True)

    def _remote(self, request):
        data = json.loads(request.content) if request.content else {}
        self.requests.append((request, data))
        if request.method == "DELETE":
            return httpx.Response(405)
        if data["method"] == "initialize":
            if not self.version:
                return httpx.Response(400)
            return success(data, {"protocolVersion": self.version, "capabilities": {"tools": {}}},
                           {"Mcp-Session-Id": "test-session", "set-cookie": "test=dropped"})
        if data["method"] == "notifications/initialized":
            return httpx.Response(202)
        value = self.sequence.pop(0)
        return value(data) if callable(value) else success(data, value)

    def test_session_initialization_pagination_call_and_cleanup(self):
        self.sequence = [{"tools": [TOOL], "nextCursor": "next"},
                         {"tools": [{**TOOL, "name": "details"}]},
                         {"structuredContent": {"orders": [1]}, "content": [{"type": "text", "text": "unused"}]}]
        with self.client as connection:
            self.assertEqual([t["name"] for t in connection.list_tools()], ["list_orders", "details"])
            self.assertEqual(connection.call_tool("details", {"day": "Monday"}), {"orders": [1]})
        self.resolved.assert_called_once_with(URL, allow_private=True)
        self.assertTrue(self.opened.call_args.kwargs["follow_redirects"] is False)
        self.assertTrue(self.opened.call_args.kwargs["trust_env"] is False)
        self.assertEqual([data.get("method") for _, data in self.requests],
                         ["initialize", "notifications/initialized", "tools/list", "tools/list", "tools/call", None])
        self.assertNotIn("id", self.requests[1][1])
        self.assertEqual(self.requests[3][1]["params"], {"cursor": "next"})
        self.assertEqual(self.requests[4][1]["params"], {"name": "details", "arguments": {"day": "Monday"}})
        self.assertEqual(self.requests[-1][0].method, "DELETE")
        for index, (request, _) in enumerate(self.requests):
            self.assertEqual(request.url.host, "192.0.2.12")
            self.assertEqual(request.headers["host"], "mcp.example.org:8344")
            self.assertEqual(request.extensions["sni_hostname"], "mcp.example.org")
            self.assertEqual(request.headers["authorization"], f"Bearer {SECRET}")
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn(SECRET.encode(), request.content)
            if index:
                self.assertEqual(request.headers["mcp-session-id"], "test-session")
                self.assertEqual(request.headers["mcp-protocol-version"], self.version)

    def test_stateless_metadata_and_header_mirrors(self):
        self.version = None
        schema = {"type": "object", "properties": {"route": {"type": "object", "properties": {
            "region": {"type": "string", "x-mcp-header": "region"},
            "new": {"type": "boolean", "x-mcp-header": "status"}}}}}
        invalid = {**TOOL, "name": "invalid", "inputSchema": {"type": "object", "x-mcp-header": "bad"}}
        self.sequence = [{"tools": [{**TOOL, "inputSchema": schema}, invalid]}, {"structuredContent": [{"id": 7}]}]
        with self.client as connection:
            self.assertEqual(len(connection.list_tools()), 1)
            self.assertEqual(connection.call_tool("list_orders", {"route": {"region": "上海", "new": False}}),
                             [{"id": 7}])
        self.assertEqual(len(self.requests), 3)
        for req, data in self.requests[1:]:
            self.assertNotIn("mcp-session-id", req.headers)
            self.assertEqual(req.headers["mcp-method"], data["method"])
            self.assertEqual(req.headers["mcp-protocol-version"], "2026-07-28")
            self.assertEqual(data["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"], "2026-07-28")
        headers = self.requests[-1][0].headers
        self.assertEqual(headers["mcp-name"], "list_orders")
        self.assertEqual(headers["mcp-param-region"], "=?base64?5LiK5rW3?=")
        self.assertEqual(headers["mcp-param-status"], "false")

    def test_json_and_sse_with_partial_lines_and_notifications(self):
        def event(data):
            first = (b"\xef\xbb\xbf: comment\r\nid: 1\r\ndata:\r\n\r\n"
                     b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n')
            last = f'data: {{"jsonrpc":"2.0","id":{data["id"]},\r\ndata: "result":{{"structuredContent":{{"ok":"上海"}}}}}}\r\n\r\n'.encode()
            return httpx.Response(200, headers={"Content-Type": "text/event-stream; charset=UTF-8"},
                                  stream=_Stream(first, *(bytes([b]) for b in last)))

        def text(*items):
            return {"content": [{"type": "text", "text": line} for line in items]}

        self.sequence = [event, text('{"n":1}', '{"n":2}'), text('[{"a":3}]'), text("notes", "line 2")]
        with self.client as connection:
            for expected in ({"ok": "上海"}, [{"n": 1}, {"n": 2}], [{"a": 3}], {"text": "notes\nline 2"}):
                self.assertEqual(connection.call_tool("list_orders", {}), expected)

    def test_invalid_or_looping_catalog_fails_closed(self):
        for responses in ([{"tools": [TOOL, TOOL]}], [{"tools": {}, "nextCursor": "x"}],
                          [{"tools": [], "nextCursor": "a"}] * 2):
            with self.subTest(responses=responses), MCPClient(URL) as client, self.assertRaises(ValueError):
                self.sequence = responses.copy()
                client.list_tools()

    def test_raw_errors_never_reach_the_caller_and_requests_are_not_replayed(self):
        responses = [
            {"isError": True, "content": [{"type": "text", "text": SECRET}]},
            lambda req: httpx.Response(302, headers={"location": "https://example.org/" + SECRET}),
            lambda req: httpx.Response(401, text=SECRET),
            lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "id": 0, "result": {"value": SECRET}}),
            lambda req: httpx.Response(200, json={"jsonrpc": "2.0", "id": req["id"],
                                                  "error": {"code": -32602, "message": SECRET}}),
            lambda req: httpx.Response(200, headers={"Content-Type": "application/json"}, content=SECRET),
            lambda req: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=b": comment\n\n"),
        ]
        for response in responses:
            with self.subTest(response=response), MCPClient(URL) as client:
                self.sequence = [response]
                with self.assertRaises(ValueError) as failure:
                    client.call_tool("list_orders", {})
                self.assertNotIn(SECRET, str(failure.exception))
                self.assertFalse(self.sequence)
        self.assertEqual(sum(req.method == "DELETE" for req, _ in self.requests), len(responses))

    def test_limits_cancellation_and_reserved_headers(self):
        with self.client as client:
            self.sequence = [{"structuredContent": {"a": "b"}}]
            with patch("kb.mcp_client._MAX_RESPONSE", 4), self.assertRaisesRegex(ValueError, "过大"):
                client.call_tool("list_orders", {})
            client.checkpoint = Mock(side_effect=ValueError("cancelled"))
            with self.assertRaisesRegex(ValueError, "cancelled"):
                client.list_tools()
            client.checkpoint = None
            client._deadline = 0
            with self.assertRaisesRegex(ValueError, "超时"):
                client.list_tools()
        for key in ("Host", "Accept-Encoding", "mcp-session-id", "Connection", "Content-Length"):
            with self.assertRaises(ValueError):
                MCPClient(URL, headers={key: "override"})

    def test_untrusted_address_and_unrecognized_version(self):
        self.resolved.side_effect = ValueError("private")
        with self.assertRaisesRegex(ValueError, "private"), MCPClient(URL):
            pass
        self.assertFalse(self.requests)
        self.resolved.side_effect = None
        self.version = "1990-01-01"
        with self.assertRaisesRegex(ValueError, "协议版本"), self.client:
            pass
        self.assertEqual(self.requests[-1][0].method, "DELETE")
