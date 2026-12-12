"""Keep the in-progress collection request while adding reusable MCP connections."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import ConnectorDraft, PersonalMCPConnection


class MCPBuilderBrowserTests(StaticLiveServerTestCase):
    def test_add_two_connections_and_switch_sources_without_leaving_mobile_builder(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media"))
        owner = get_user_model().objects.create_user("mcp-builder-owner")
        self.client.force_login(owner)
        cookie = self.client.cookies[settings.SESSION_COOKIE_NAME].value
        url = self.live_server_url + reverse("kb:connector_builder")
        requirement = "每天早上八点汇总未完成的订单"
        sources = [
            ("Warehouse", "https://warehouse.example.test/mcp", "list_orders"),
            ("Accounting", "https://accounting.example.test/mcp", "list_invoices"),
        ]
        selected = {}
        errors = []
        with patch("kb.mcp_client.MCPClient") as transport, sync_playwright() as playwright:
            server = transport.return_value.__enter__.return_value
            browser = playwright.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 375, "height": 812}, reduced_motion="reduce")
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME, "value": cookie,
                                           "url": self.live_server_url}])
                page.context.route("**/*", lambda route: route.continue_()
                                   if route.request.url.startswith(self.live_server_url + "/") else route.abort())
                page.set_default_timeout(5000)
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url)
                prompt = page.locator("#connectorPrompt")
                prompt.fill(requirement)
                picker = page.locator("#connectorSourceSelect")
                dialog = page.locator("#connectorMcpDialog")
                form = dialog.locator(".mcp-form")
                tools = page.locator("#connectorMcpTools code")
                manage = page.locator('#connectorSource a[href$="#mcp-connections"]')
                expect(manage).to_be_hidden()

                # Close while discovery is in flight. A late response must not populate the next dialog.
                pending = []
                discovery = self.live_server_url + reverse("accounts:mcp_connections")
                page.route(discovery, lambda route: pending.append(route), times=1)
                page.locator("#connectorMcpAdd").click()
                form.locator("[name=name]").fill("Canceled")
                form.locator("[name=url]").fill(sources[0][1])
                form.locator("[name=mcp_token]").fill("canceled-token")
                with page.expect_request(discovery):
                    form.locator("button[value=discover]").click()
                page.keyboard.press("Escape")
                expect(dialog).to_be_hidden()
                expect(form.locator("[name=mcp_token]")).to_have_value("")
                page.locator("#connectorMcpAdd").click()
                pending[0].fulfill(json={"ok": True, "tools": [{"name": "stale", "read_only": True}]})
                expect(form.locator("[name=tools]")).to_have_count(0)
                dialog.locator("[data-mcp-close]").click()
                expect(prompt).to_have_value(requirement)

                for name, endpoint, tool in sources:
                    server.list_tools.return_value = [
                        {"name": tool, "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
                        {"name": "other_read", "annotations": {"readOnlyHint": True}},
                    ]
                    page.locator("#connectorMcpAdd").click()
                    expect(dialog).to_be_visible()
                    expect(form.locator("[name=mcp_token]")).to_have_value("")
                    form.locator("[name=name]").fill(name)
                    form.locator("[name=url]").fill(endpoint)
                    form.locator("[name=mcp_token]").fill("fixture-token-" + name)
                    form.locator("button[value=discover]").click()
                    expect(form.locator("[name=tools]")).to_have_count(2)
                    save = form.locator("button[value=save]")
                    expect(save).to_be_disabled()
                    form.locator(f'[name=tools][value="{tool}"]').check()
                    self.assertTrue(dialog.evaluate("el => el.scrollWidth <= el.clientWidth + 1"))
                    save.click()
                    expect(dialog).to_be_hidden()
                    expect(form.locator("[name=mcp_token]")).to_have_value("")
                    expect(manage).to_be_visible()
                    expect(tools).to_have_text([tool])
                    expect(picker.locator("option:checked")).to_contain_text(name)
                    selected[name] = picker.input_value()
                    expect(prompt).to_have_value(requirement)
                    expect(page).to_have_url(url)
                    self.assertEqual(len(page.context.pages), 1)
                picker.select_option(selected["Warehouse"])
                expect(tools).to_have_text(["list_orders"])
                expect(prompt).to_have_value(requirement)
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"))
                server.call_tool.assert_not_called()
                self.assertFalse(errors, errors)
            finally:
                browser.close()
        self.assertEqual(selected, {row.name: str(row.pk) for row in PersonalMCPConnection.objects.filter(user=owner)})
        self.assertFalse(ConnectorDraft.objects.exists())
