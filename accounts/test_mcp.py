"""Personal MCP server discovery, access control and credential lifecycle."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import TestCase, override_settings
from django.urls import reverse

from kb.feed_credentials import _cipher
from kb.mcp_profiles import connection_for, connection_headers, connections_for
from kb.models import PersonalMCPConnection


TOKEN = "test-only-bearer-token"
ENDPOINT = "https://example.org/mcp"
TOOLS = [
    {"name": "orders", "description": "List orders", "annotations": {"readOnlyHint": True}},
    {"name": "details", "description": "Read details " + TOKEN},
    {"name": "cancel", "annotations": {"destructiveHint": True}},
    {"name": "update", "annotations": {"readOnlyHint": False}},
    {"name": "ambiguous", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
]


class MCPProfileTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root))
        self.user = get_user_model().objects.create_user("collector")
        self.other = get_user_model().objects.create_user("second")
        self.client.force_login(self.user)
        self.url = reverse("accounts:mcp_connections")
        self.profile = reverse("accounts:profile")
        self.payload = {"name": "Warehouse", "url": ENDPOINT, "mcp_token": TOKEN, "tools": ["orders"]}
        self.transport = self.enterContext(patch("kb.mcp_client.MCPClient"))
        self.mcp = self.transport.return_value.__enter__.return_value
        self.mcp.list_tools.return_value = TOOLS

    def submit(self, action="save", **changes):
        return self.client.post(self.url, {**self.payload, "action": action, **changes},
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def create(self, **changes):
        response = self.submit(**changes)
        self.assertEqual(response.status_code, 200, response.content)
        return PersonalMCPConnection.objects.get()

    def test_discovery_only_lists_eligible_tools(self):
        response = self.submit("discover")
        self.assertEqual([t["name"] for t in response.json()["tools"]], ["orders", "details"])
        self.assertNotContains(response, TOKEN)
        self.assertFalse(PersonalMCPConnection.objects.exists())
        self.transport.assert_called_once_with(ENDPOINT, headers={"Authorization": "Bearer " + TOKEN},
                                               allow_private=False)
        self.mcp.list_tools.assert_called_once()
        self.mcp.call_tool.assert_not_called()
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.mcp.list_tools.side_effect = ValueError(TOKEN)
        response = self.submit("discover")
        self.assertNotContains(response, TOKEN, status_code=400)

    def test_save_returns_only_the_selected_connection_metadata(self):
        self.assertNotIn("connection", self.submit("discover").json())
        response = self.submit(tools=["orders", "details", "orders"], confirm_readonly="on")
        entry = PersonalMCPConnection.objects.get()
        expected = {"id": str(entry.pk), "name": "Warehouse", "tools": ["details", "orders"]}
        self.assertEqual(response.json(), {"ok": True, "message": "MCP 连接已保存。", "connection": expected})
        self.assertNotContains(response, ENDPOINT)
        self.assertNotContains(response, TOKEN)
        self.assertNotContains(response, entry.encrypted_token)
        updated = self.submit(connection_id=entry.pk, mcp_token="", name="  Orders  ")
        self.assertEqual(updated.json()["connection"], {**expected, "name": "Orders", "tools": ["orders"]})
        self.assertNotIn("connection", self.submit("delete", connection_id=entry.pk).json())

    def test_inline_save_and_profile_include_all_personal_connections(self):
        PersonalMCPConnection.objects.bulk_create([
            PersonalMCPConnection(user=self.user, name=f"Site {i:03}", url=ENDPOINT, allowed_tools=["orders"])
            for i in range(120)
        ])
        PersonalMCPConnection.objects.create(user=self.other, name="Warehouse", url=ENDPOINT)
        added = self.submit().json()["connection"]
        duplicate = self.submit()
        self.assertEqual(duplicate.status_code, 400)
        self.assertNotIn("connection", duplicate.json())
        catalog = self.client.get(reverse("kb:mcp_connections")).json()["connections"]
        self.assertEqual(len(catalog), 121)
        self.assertEqual(catalog[-1], added)
        page = self.client.get(self.profile)
        self.assertEqual([row["id"] for row in page.context["mcp_connections"]], [row["id"] for row in catalog])
        self.assertContains(page, 'name="connection_id" value="' + added["id"] + '"')

    def test_manual_approval_and_tool_validation(self):
        for selected in ([], ["cancel"], ["ambiguous"], ["update"], ["missing"], ["orders", "missing"]):
            self.assertEqual(self.submit(tools=selected, confirm_readonly="on").status_code, 400)
        self.assertEqual(self.submit(tools=["details"]).status_code, 400)
        self.assertFalse(PersonalMCPConnection.objects.exists())
        entry = self.create(tools=["details"], confirm_readonly="on")
        self.assertEqual(entry.allowed_tools, ["details"])
        self.mcp.list_tools.return_value = [{"name": "details", "annotations": {"readOnlyHint": False}}]
        self.assertEqual(self.submit(connection_id=str(entry.pk), tools=["details"],
                                     confirm_readonly="on").status_code, 400)

    def test_encrypted_token_rotate_keep_remove_and_delete(self):
        entry = self.create()
        self.assertNotIn(TOKEN, entry.encrypted_token)
        self.assertEqual(connection_headers(entry), {"Authorization": "Bearer " + TOKEN})
        page = self.client.get(self.profile)
        self.assertContains(page, 'id="mcp-connections"')
        self.assertContains(page, "Warehouse")
        self.assertNotContains(page, TOKEN)
        self.assertNotContains(page, entry.encrypted_token)
        self.assertNotContains(page, 'name="allow_private"')
        self.assertEqual(self.submit(connection_id=entry.pk, mcp_token="").status_code, 200)
        self.assertEqual(connection_headers(connection_for(self.user, entry.pk)), connection_headers(entry))
        self.assertEqual(self.submit(connection_id=entry.pk, mcp_token="next").status_code, 200)
        self.assertEqual(connection_headers(connection_for(self.user, entry.pk)), {"Authorization": "Bearer next"})
        self.assertEqual(self.submit(connection_id=entry.pk, mcp_token="", clear_token="on").status_code, 200)
        self.assertEqual(connection_headers(connection_for(self.user, entry.pk)), {})
        self.assertEqual(self.submit("delete", connection_id=entry.pk).status_code, 200)
        with self.assertRaises(ValueError):
            connection_for(self.user, entry.pk)

    def test_other_users_cannot_access_or_retarget_saved_connections(self):
        entry = self.create()
        self.transport.reset_mock()
        self.assertEqual(self.submit("discover", connection_id=entry.pk, mcp_token="", url=ENDPOINT + "2").status_code, 400)
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(self.profile), "Warehouse")
        self.assertFalse(connections_for(self.other).exists())
        for action in ("discover", "save", "delete"):
            self.assertEqual(self.submit(action, connection_id=entry.pk, mcp_token="").status_code, 400)
        self.transport.assert_not_called()
        with self.assertRaises(ValueError):
            connection_for(self.other, entry.pk)
        self.assertEqual(self.submit().status_code, 200)
        self.assertEqual(self.submit(name="Finance").status_code, 200)
        self.assertEqual(self.submit(name="Finance").status_code, 400)
        self.assertEqual(connections_for(self.other).count(), 2)
        self.user.is_active = False
        self.user.save()
        with self.assertRaises(ValueError):
            connection_for(self.user, entry.pk)

    def test_invalid_urls_and_restricted_private_network(self):
        for url in ("https://a@example.org/mcp", ENDPOINT + "?token=secret", ENDPOINT + "#fragment",
                    "ftp://example.org/path", "http://example.org/mcp"):
            self.assertEqual(self.submit("discover", url=url).status_code, 400)
        self.assertEqual(self.submit(allow_private="on").status_code, 400)
        self.assertEqual(self.submit("delete", connection_id="bad").status_code, 400)
        self.assertEqual(self.submit("discover", connection_id=uuid4()).status_code, 400)
        self.transport.assert_not_called()
        self.user.is_staff = True
        self.user.save()
        entry = self.create(allow_private="on")
        self.assertTrue(connection_for(self.user, entry.pk).allow_private)
        get_user_model().objects.filter(pk=self.user.pk).update(is_staff=False)
        with self.assertRaises(ValueError):
            connection_for(self.user, entry.pk)

    def test_missing_credential_key_is_never_regenerated(self):
        from django.conf import settings
        entry = self.create()
        key = settings.DATA_DIR / "secrets" / "feed-credentials.key"
        key.unlink()
        with self.assertRaises(ValueError):
            _cipher(create=True)
        self.assertFalse(key.exists())
        with self.assertRaises(ValueError):
            connection_headers(entry)


class MCPProfileBrowserTests(StaticLiveServerTestCase):
    def test_mobile_discovery_approval_and_delete(self):
        from django.conf import settings
        from playwright.sync_api import expect, sync_playwright

        from kb.browser_runtime import launch_options

        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media"))
        self.client.force_login(get_user_model().objects.create_user("browser-user"))
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("accounts:profile") + "#mcp-connections"
        with patch("kb.mcp_client.MCPClient") as transport, sync_playwright() as playwright:
            mcp = transport.return_value.__enter__.return_value
            mcp.list_tools.return_value = TOOLS
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "url": self.live_server_url,
                                           "value": cookie}])
                page.add_init_script("localStorage.setItem('fos-language','en')")
                page.goto(url)
                page.set_default_timeout(5000)
                section = page.locator("#mcp-connections")
                expect(section.locator("h2")).to_have_text("MCP connections")
                self.assertNotIn("plaud", section.locator(".mcp-form").inner_html().lower())
                section.locator("input[name=name]").fill("Warehouse")
                section.locator("input[name=url]").fill(ENDPOINT)
                section.locator("input[name=mcp_token]").fill(TOKEN)
                section.locator("[value=discover]").click()
                expect(section.locator("input[name=tools]")).to_have_count(2)
                expect(section.locator("[value=save]")).to_be_disabled()
                section.locator("[value=details]").check()
                expect(section.locator("[value=save]")).to_be_disabled()
                section.locator("[name=confirm_readonly]").check()
                expect(section.locator("[value=save]")).to_be_enabled()
                self.assertTrue(section.evaluate("e => e.scrollWidth <= e.clientWidth"))
                self.assertNotIn(TOKEN, section.inner_text())
                section.locator("[value=save]").click()
                saved = section.locator(".mcp-entry").first
                expect(saved.locator("summary").first).to_contain_text("Warehouse")
                saved.locator("summary").first.click()
                expect(saved.locator("input[name=url]")).to_have_attribute("readonly", "")
                expect(saved.locator("input[name=mcp_token]")).to_have_value("")
                saved.locator(".mcp-remove summary").click()
                saved.locator("[value=delete]").click()
                expect(section.locator(".mcp-entry")).to_have_count(1)
                mcp.call_tool.assert_not_called()
            finally:
                browser.close()
        self.assertFalse(PersonalMCPConnection.objects.exists())
