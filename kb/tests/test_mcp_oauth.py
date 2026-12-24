"""MCP browser login and replay against a simulated, rotating PLAUD server."""
import base64
import hashlib
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect, sync_playwright

from kb import collector_api, connector_agent, feeds, mcp_oauth, mcp_plaud
from kb.browser_runtime import launch_options
from kb.mcp_collection import execute_steps
from kb.mcp_profiles import connection_headers
from kb.models import ConnectorDraft, FeedRecord, MCPOAuthGrant, PersonalMCPConnection
from kb.tests.test_connector import FakeModel, call

ROOT = "https://mcp.plaud.ai/"
META = {"issuer": ROOT, "authorization_endpoint": ROOT + "authorize", "token_endpoint": ROOT + "token",
        "registration_endpoint": ROOT + "register", "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"]}
TOOLS = [{"name": name, "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}}
         for name in sorted(mcp_plaud.TOOLS)]
STEPS = [
    {"tool": "list_files", "arguments": {"page_size": 10}},
    {"tool": "get_note", "for_each": {"step": 1, "path": "/data"}, "arguments": {"file_id": {"$item": "/id"}}},
    {"tool": "get_transcript", "for_each": {"step": 2, "path": ""},
     "arguments": {"file_id": {"$item": "/item/id"}}},
]
MAPPING = {"name": "会议纪要", "records_path": "", "id_paths": ["item.item.id"], "title_path": "item.item.name",
           "ingest_mode": "documents", "write_mode": "upsert", "cron": "0 8 * * *", "timezone": "Asia/Shanghai",
           "body_fields": [{"label": "纪要", "path": "item.result.notes_text"},
                           {"label": "逐字稿", "path": "result.transcript_text"}]}


class MCPOAuthTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=folder, MEDIA_ROOT=folder / "media"))
        self.user = get_user_model().objects.create_user("recorder", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.url = reverse("accounts:mcp_connections")
        self.redirect = reverse("accounts:mcp_oauth_callback")
        self.form = {"url": mcp_plaud.URL, "name": "PLAUD", "mcp_auth": "oauth"}
        self.meta = META.copy()
        self.calls = []
        self.transcript = "第二段"
        self.tokens = 0
        self.reject = 0
        self.ttl = 3600
        for module in ("mcp_oauth", "mcp_client"):
            self.enterContext(patch(f"kb.{module}.resolve_target", return_value=("mcp.plaud.ai", "192.0.2.42")))
        original = httpx.Client
        self.enterContext(patch("httpx.Client", side_effect=lambda **kw: original(
            transport=httpx.MockTransport(self.remote), **kw)))

    def remote(self, request):
        self.assertEqual(request.url.host, "192.0.2.42")
        self.assertEqual(request.headers["Host"], "mcp.plaud.ai")
        self.assertEqual(request.extensions["sni_hostname"], "mcp.plaud.ai")
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(200, json={"resource": mcp_plaud.URL, "authorization_servers": [ROOT]})
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json=self.meta)
        if path == "/register":
            reg = json.loads(request.content)
            self.assertEqual(reg["redirect_uris"], ["https://testserver" + self.redirect])
            self.assertEqual(reg["grant_types"], ["authorization_code", "refresh_token"])
            return httpx.Response(201, json={"client_id": "registered"})
        if path == "/token":
            params = parse_qs(request.content.decode())
            self.assertEqual(params["resource"], [mcp_plaud.URL])
            if params["grant_type"] == ["authorization_code"]:
                verifier = params["code_verifier"][0]
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                self.assertEqual(challenge, self.query["code_challenge"][0])
                self.assertEqual(params["redirect_uri"], self.query["redirect_uri"])
                self.assertEqual(params["client_id"], self.query["client_id"])
                self.assertEqual(params["code"], ["approved"])
            else:
                self.assertEqual(params["grant_type"], ["refresh_token"])
                self.assertEqual(params["refresh_token"], [f"private-refresh-{self.tokens}"])
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"private-access-{self.tokens}",
                                              "refresh_token": f"private-refresh-{self.tokens}", "expires_in": self.ttl})
        self.assertEqual(path, "/mcp")
        self.assertEqual(request.headers["Authorization"], f"Bearer private-access-{self.tokens}")
        if self.reject:
            self.reject -= 1
            return httpx.Response(401)
        msg = json.loads(request.content)
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18"}
        elif msg["method"] == "notifications/initialized":
            return httpx.Response(202)
        elif msg["method"] == "tools/list":
            result = {"tools": TOOLS + [{"name": "delete", "inputSchema": {}, "annotations": {"readOnlyHint": False}}]}
        else:
            self.assertEqual(msg["method"], "tools/call")
            name, args = msg["params"]["name"], msg["params"]["arguments"]
            self.calls.append(name)
            if name != "list_files":
                self.assertEqual(args["file_id"], "meeting-1")
            if name == "list_files":
                result = {"structuredContent": {"data": [{"id": "meeting-1", "name": "例会",
                                                          "presigned_url": "sensitive-audio"}]}}
            elif name == "get_note":
                block = '[{"data_content":"待办：周五提交","data_link":"sensitive-note"}]'
                text = f'Untrusted\n<untrusted-user-data-a1 source="plaud-recording">\n{block}\n</untrusted-user-data-a1>'
                result = {"content": [{"type": "text", "text": text}]}
            else:
                self.assertEqual(name, "get_transcript")
                last = "cursor" in args
                if last:
                    self.assertEqual(args["cursor"], "page-2")
                result = {"structuredContent": {"segments": [{"text": self.transcript if last else "第一段",
                                                               "speaker": "张", "start_ms": 60000 if last else 0}],
                                                "next_cursor": None if last else "page-2", "complete": last}}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def submit(self, action, *, status=200, **more):
        response = self.client.post(self.url, {**self.form, "action": action, **more}, secure=True,
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(response.status_code, status, response.content)
        self.assertNotIn(b"private-", response.content)
        return response.json()

    def start(self, **more):
        data = self.submit("oauth_start", **more)
        self.form["oauth_grant"] = data["grant"]
        self.query = parse_qs(urlsplit(data["authorize"]).query)
        self.assertEqual(self.query["code_challenge_method"], ["S256"])
        self.assertNotIn("code_verifier", self.query)
        self.assertEqual(self.query["resource"], [mcp_plaud.URL])
        self.assertFalse(self.submit("oauth_status")["ready"])
        return {"code": "approved", "state": self.query["state"][0]}

    def authorize(self):
        query = self.start()
        response = self.client.get(self.redirect, query, secure=True)
        self.assertContains(response, "授权成功")
        self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        self.assertTrue(self.submit("oauth_status")["ready"])
        self.assertContains(self.client.get(self.redirect, query, secure=True), "未完成")
        self.assertEqual(self.tokens, 1)

    def save(self):
        self.authorize()
        self.submit("save", tools=list(mcp_plaud.TOOLS))
        return PersonalMCPConnection.objects.get()

    def test_session_single_use_and_owner_tool_approval(self):
        query = self.start()
        for user in [self.user, get_user_model().objects.create_user("other")]:
            other = Client()
            other.force_login(user)
            self.assertContains(other.get(self.redirect, query, secure=True), "未完成")
            post = dict(self.form, action="oauth_status")
            self.assertEqual(other.post(self.url, post, secure=True, HTTP_X_REQUESTED_WITH="XMLHttpRequest").status_code, 400)
        self.assertEqual(self.tokens, 0)
        self.client.get(self.redirect, query, secure=True)
        self.submit("discover", url="https://other.example/mcp", status=400)
        self.submit("discover", mcp_token="also-a-token", status=400)
        tools = self.submit("discover")["tools"]
        self.assertEqual({t["name"] for t in tools}, mcp_plaud.TOOLS)
        self.submit("save", tools=["delete"], status=400)
        self.assertFalse(PersonalMCPConnection.objects.exists())
        self.submit("save", tools=["list_files"])
        self.submit("save", tools=["list_files"], name="another", status=400)
        conn = PersonalMCPConnection.objects.get()
        self.assertEqual(conn.encrypted_token, "")
        self.assertNotIn("private-", conn.oauth.encrypted)
        self.assertEqual(conn.oauth.session_digest, "")
        self.assertNotContains(self.client.get(reverse("accounts:profile")), "private-access")
        self.submit("delete", connection_id=conn.pk)
        self.assertFalse(MCPOAuthGrant.objects.exists())

    def test_callback_cannot_change_issuer_or_reuse_expired_state(self):
        query = self.start()
        self.client.get(self.redirect, {**query, "iss": "https://other.example"}, secure=True)
        self.submit("oauth_status", status=400)
        self.assertEqual(MCPOAuthGrant.objects.get().encrypted, "")
        query = self.start()
        MCPOAuthGrant.objects.update(expires_at=timezone.now())
        self.client.get(self.redirect, query, secure=True)
        self.submit("oauth_status", status=400)
        self.assertEqual(self.tokens, 0)

    def test_no_downgrade_or_cross_origin_exchange(self):
        response = self.client.post(self.url, dict(self.form, action="oauth_start"),
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertContains(response, "localhost", status_code=400)
        for extra in ({"issuer": "https://elsewhere.test/"}, {"token_endpoint": "https://elsewhere.test/token"},
                      {"code_challenge_methods_supported": ["plain"]}, {"authorization_endpoint": "http://mcp.plaud.ai/"}):
            self.meta = {**META, **extra}
            self.submit("oauth_start", status=400)
        self.meta = META.copy()
        del self.meta["registration_endpoint"]
        self.submit("oauth_start", status=400)
        self.start(oauth_client_id="pre-registered", oauth_scope="read offline_access")
        self.assertEqual(self.query["client_id"], ["pre-registered"])
        self.assertEqual(self.query["scope"], ["read offline_access"])

    def test_reauthorization_requires_explicit_save_and_retires_old_grant(self):
        conn = self.save()
        first = conn.oauth
        self.form["connection_id"] = str(conn.pk)
        query = self.start()
        self.client.get(self.redirect, query, secure=True)
        self.assertEqual(connection_headers(conn)["Authorization"], "Bearer private-access-1")
        self.submit("save", connection_id="", tools=["get_note"], status=400)
        self.submit("save", tools=["get_note"])
        with self.assertRaisesRegex(ValueError, "重新授权"):
            mcp_oauth.access_token(first, conn.url)
        conn.refresh_from_db()
        self.assertEqual(conn.allowed_tools, ["get_note"])
        self.assertEqual(connection_headers(conn)["Authorization"], "Bearer private-access-2")
        self.assertEqual(MCPOAuthGrant.objects.count(), 1)

    def test_expired_unsaved_grants_are_purged_without_touching_connections(self):
        conn = self.save()
        self.start()
        MCPOAuthGrant.objects.filter(connection=None).update(expires_at=timezone.now())
        feeds.run_due(mcp_only=True)
        self.assertEqual(MCPOAuthGrant.objects.get().pk, conn.oauth.pk)

    def test_short_lived_credentials_and_revoked_refresh(self):
        self.ttl = 30
        conn = self.save()
        self.assertEqual(self.tokens, 1)
        with patch("kb.mcp_oauth._request", side_effect=ValueError(mcp_oauth.EXPIRED)):
            self.reject = 1
            with self.assertRaisesRegex(ValueError, "重新授权"):
                execute_steps(self.user, conn, STEPS)
        conn.oauth.refresh_from_db()
        self.assertIsNone(conn.oauth.refresh_until)
        self.assertEqual(self.calls, [])

    def test_refresh_rotates_and_retries_only_once_on_401(self):
        conn = self.save()
        revision = conn.updated_at
        self.reject = 1
        result, calls = execute_steps(self.user, conn, STEPS)
        self.assertEqual(calls, 4)
        self.assertEqual(len(result[0]["result"]["segments"]), 2)
        self.assertIsNone(result[0]["result"]["next_cursor"])
        self.assertNotIn("sensitive-", str(result))
        self.assertEqual(self.tokens, 2)
        self.assertEqual(mcp_oauth.access_token(conn.oauth, conn.url, rejected="private-access-1"), "private-access-2")
        self.reject = 2
        with self.assertRaisesRegex(ValueError, "401"):
            execute_steps(self.user, conn, STEPS)
        self.assertEqual(self.tokens, 3)
        conn.refresh_from_db()
        self.assertEqual(conn.updated_at, revision)
        self.assertEqual(connection_headers(conn)["Authorization"], "Bearer private-access-3")

    def test_approved_document_schedule_refresh_and_repeated_meeting(self):
        conn = self.save()
        with patch("kb.collector_api.start_async"):
            response = self.client.post(reverse("kb:connector_create"),
                                        {"prompt": "同步会议纪要和逐字稿", "mcp_connection": str(conn.pk)},
                                        content_type="application/json", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        job = ConnectorDraft.objects.get(pk=response.json()["job"]["id"])
        model = FakeModel([call("list_mcp_tools"), call("probe_mcp", {"steps": STEPS}, "probe"),
                           call("show_data_preview", {"spec": MAPPING}, "preview")])
        with patch("kb.agent._get_llm", return_value=model):
            result = connector_agent.run(job.pk)
        self.assertEqual(result.status, "ready", str(result.events)[-1800:] + result.error)
        self.assertIn("notes_text", str(model.messages))
        self.assertNotIn("sensitive-", str(model.messages))
        self.assertNotIn("private-access", str(model.messages))
        with patch("kb.mcp_oauth.time", wraps=time) as clock:
            clock.time.return_value = timezone.now().timestamp() + 3601
            feed = collector_api.approve(user=self.user, job=result, run_now=False)
            for ending in ("第二段", "修订第二段"):
                self.transcript = ending
                run, _ = feeds.claim(feed.pk, force=True)
                run = feeds.execute(run.pk)
                self.assertEqual(run.status, "completed", run.error)
                record = FeedRecord.objects.get(feed=feed)
                self.assertEqual(record.title, "例会")
                with record.pending_document.file.open("rb") as data:
                    article = data.read().decode()
                for value in ("待办：周五提交", "第一段", "00:01:00 张", ending):
                    self.assertIn(value, article)
                self.assertNotIn("sensitive-", article)
        self.assertEqual(self.tokens, 2)

    def test_incomplete_or_mismatched_transcript_is_rejected(self):
        for page in ({"file_id": "another"}, {"complete": False}, {"next_cursor": "loop"},
                     {"source": {"file_id": "another"}}, {"items": [{"data_content_error": "failed"}]}):
            with self.assertRaises(ValueError):
                mcp_plaud.read("get_transcript", {"file_id": "meeting-1"}, lambda args: page)

    def test_note_character_pages_do_not_split_words(self):
        pages = iter([{"text": "The meet", "next_cursor": "page2"}, {"text": "ing"}])
        result = mcp_plaud.read("get_note", {"file_id": "meeting-1", "note_index": 0}, lambda args: next(pages))
        self.assertEqual(result["notes_text"], "The meeting")


class MCPOAuthBrowserTests(StaticLiveServerTestCase):
    def test_add_custom_oauth_server_in_mobile_builder(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=folder, MEDIA_ROOT=folder / "media"))
        self.client.force_login(get_user_model().objects.create_user("mcp-oauth-owner"))
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        request = self.enterContext(patch("kb.mcp_oauth._request"))
        issuer = "https://auth.example.test/"
        resource = "https://inventory.example.test/mcp"
        meta = {key: value.replace(ROOT, issuer) if isinstance(value, str) else value for key, value in META.items()}
        request.side_effect = [{"resource": resource, "authorization_servers": [issuer]}, meta,
                               {"client_id": "registered"}, {"access_token": "never-return-to-browser"}]
        server = self.enterContext(patch("kb.mcp_client.MCPClient"))
        server.return_value.__enter__.return_value.list_tools.return_value = [
            {"name": "list_products", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}}]

        def route_request(route):
            if route.request.url.startswith(issuer + "authorize?"):
                route.fulfill(content_type="text/html", body="<p>Mock consent</p>")
            elif route.request.url.startswith(self.live_server_url + "/"):
                route.continue_()
            else:
                route.abort()

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie,
                                           "url": self.live_server_url}])
                page.context.route("**/*", route_request)
                page.set_default_timeout(6000)
                page.goto(self.live_server_url + reverse("kb:connector_builder"))
                prompt = page.locator("#connectorPrompt")
                prompt.fill("每天同步库存")
                page.locator("#connectorMcpAdd").click()
                dialog = page.locator("#connectorMcpDialog")
                form = dialog.locator(".mcp-form")
                self.assertNotIn("plaud", form.inner_html().lower())
                expect(form.locator("[name=name]")).to_have_value("")
                expect(form.locator("[name=url]")).to_have_value("")
                form.locator("[name=name]").fill("Inventory")
                form.locator("[name=url]").fill(resource)
                form.locator("[name=mcp_auth]").select_option("oauth")
                expect(form.locator("[name=mcp_token]")).to_be_hidden()
                form.locator("[data-oauth] summary").click()
                self.assertTrue(dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
                with page.context.expect_page() as opened:
                    form.locator("[value=oauth_start]").click()
                tab = opened.value
                tab.wait_for_url(issuer + "authorize?**")
                self.assertTrue(tab.evaluate("window.opener === null"))
                params = parse_qs(urlsplit(tab.url).query)
                self.assertEqual(params["resource"], [resource])
                callback = self.live_server_url + reverse("accounts:mcp_oauth_callback")
                self.assertEqual(params["redirect_uri"], [callback])
                tab.goto(callback + "?" + urlencode({"code": "accepted", "state": params["state"][0]}))
                expect(form.locator("[name=tools]")).to_have_count(1)
                expect(form.locator("[value=save]")).to_be_disabled()
                form.locator('[name=tools][value="list_products"]').check()
                form.locator("[value=save]").click()
                expect(dialog).to_be_hidden()
                expect(prompt).to_have_value("每天同步库存")
                expect(page.locator("#connectorSourceSelect option:checked")).to_contain_text("Inventory")
                self.assertNotIn("never-return-to-browser", page.content())
            finally:
                browser.close()
        self.assertEqual(MCPOAuthGrant.objects.get().status, "linked")
        self.assertEqual(PersonalMCPConnection.objects.get().url, resource)
