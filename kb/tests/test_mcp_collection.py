import json
from copy import deepcopy
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import collector_api, connector_agent, feeds
from kb.connector_tools import check_spec
from kb.feed_credentials import _cipher
from kb.feed_http import fetch_batch
from kb.mcp_collection import bind_spec, discover, execute_steps, validate_steps, verify
from kb.models import ConnectorDraft, KnowledgeFeed, PersonalMCPConnection
from kb.tests.test_connector import FakeModel, call


STEPS = [
    {"tool": "find", "arguments": {"state": "open", "from": {"$time": "today", "days": -1}}},
    {"tool": "detail", "for_each": {"step": 1, "path": "/orders"},
     "arguments": {"warehouse": {"$step": 1, "path": "/site"}, "id": {"$item": "/id"}}},
]
MAPPING = {"name": "采购订单", "records_path": "", "id_paths": ["item.id"], "write_mode": "upsert",
           "body_fields": [{"label": "编号", "path": "item.id"}, {"label": "金额", "path": "result.total"}],
           "cron": "0 8 * * *", "timezone": "Asia/Shanghai"}


class MCPCollectionTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = override_settings(DATA_DIR=folder.name)
        config.enable()
        self.addCleanup(config.disable)
        self.user = get_user_model().objects.create_user("author", is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        self.secret = "sensitive-bearer-value"
        self.conn = PersonalMCPConnection.objects.create(
            name="采购系统", url="https://mcp.example.test/mcp", user=self.user,
            allowed_tools=["find", "detail"], encrypted_token=_cipher(create=True).encrypt(self.secret.encode()).decode())
        self.connection_id = str(self.conn.pk)
        transport = patch("kb.mcp_collection.MCPClient")
        self.transport = transport.start()
        self.addCleanup(transport.stop)
        self.server = self.transport.return_value.__enter__.return_value
        self.server.list_tools.return_value = [
            {"name": "find", "inputSchema": {"type": "object"}, "description": "search " + self.secret},
            {"name": "detail", "inputSchema": {"type": "object", "required": ["id"]}},
            {"name": "erase", "annotations": {"destructiveHint": True}},
            {"name": "other"},
        ]
        self.price = 45
        self.server.call_tool.side_effect = self.serve
        start = patch("kb.collector_api.start_async")
        start.start()
        self.addCleanup(start.stop)

    def serve(self, name, args):
        if name == "find":
            return {"orders": [{"id": "A"}, {"id": "B"}], "site": "WH1",
                    "next": "cursor-2" if args.get("after") else "cursor-1"}
        return {"total": self.price, "echo": self.secret, "token": "private"}

    def post(self, name, body, *args):
        return self.client.post(reverse("kb:" + name, args=args), data=body, content_type="application/json",
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def draft(self):
        created = self.post("connector_create", {"prompt": "每天八点同步未结采购订单", "mcp_connection": self.connection_id})
        self.assertEqual(created.status_code, 202, created.content)
        data = created.json()["job"]
        self.assertEqual(data["mcp_name"], self.conn.name)
        self.assertFalse(data["credential_url"])
        return ConnectorDraft.objects.get(pk=data["id"])

    def preview(self, steps=STEPS, mapping=MAPPING, job=None):
        job = job or self.draft()
        model = FakeModel([call("list_mcp_tools"), call("probe_mcp", {"steps": steps}, "probe"),
                           call("show_data_preview", {"spec": mapping}, "preview")])
        with patch("kb.agent._get_llm", return_value=model):
            result = connector_agent.run(job.pk)
        self.assertEqual(result.status, "ready", str(result.events)[-1800:] + result.error)
        self.assertEqual(result.spec["mcp"]["steps"], steps)
        self.assertEqual(result.preview["items"], 2)
        self.assertNotIn("browser_open", model.tools)
        self.assertNotIn("set_source_access", model.tools)
        self.assertNotIn("probe_api", model.tools)
        schema = model.tools["show_data_preview"]["function"]["parameters"]["properties"]["spec"]
        self.assertNotIn("url", schema["properties"])
        self.assertTrue({"cron", "timezone"} <= schema["properties"].keys())
        self.assertNotIn(self.secret, str(model.messages) + str(result.events) + str(result.preview) + str(result.spec))
        self.assertIn("Bearer " + self.secret, str(self.transport.call_args))
        return result

    def test_omitted_schedule_uses_clear_request_or_inherits_active_feed(self):
        mapping = {k:v for k,v in MAPPING.items() if k not in ("cron","timezone")}
        job = self.preview(mapping=mapping)
        self.assertIn("T08:00:00", job.preview["schedule"]["next_run_at"])
        feed = collector_api.approve(user=self.user,job=job,run_now=False)
        self.assertEqual(feed.cron, "0 8 * * *")
        feed.cron="30 13 * * 1-5"; feed.timezone="Europe/Berlin"
        feed.save(update_fields=["cron","timezone"])
        child=collector_api.refine_draft(user=self.user,job=job,requirement="再加一个字段")
        revised=self.preview(job=child,mapping=mapping)
        self.assertEqual((revised.spec["cron"],revised.spec["timezone"]),(feed.cron,feed.timezone))
        updated=collector_api.approve(user=self.user,job=revised,run_now=False)
        self.assertEqual((updated.cron,updated.timezone),(feed.cron,feed.timezone))

    def test_dynamic_mcp_keys_and_nested_validation_use_the_published_schema(self):
        self.server.list_tools.return_value[0]["inputSchema"]={
            "type":"object","properties":{"limit":{"type":"integer"},"details":{"type":"object",
                "required":["state"],"properties":{"state":{"type":"string"}}}},
            "patternProperties":{"^filter_[a-z]+$":{"type":"string"}},"additionalProperties":False}
        def probe(**args):
            return execute_steps(self.user,self.conn,[{"tool":"find","arguments":args}])
        probe(limit=10,filter_date="2026-01-01")
        with self.assertRaisesRegex(ValueError,"arguments.details"):
            probe(details={})
        with self.assertRaisesRegex(ValueError,"arguments.filter_date"):
            probe(filter_date=42)
        with self.assertRaises(ValueError):
            probe(extra_name="unknown")
        self.server.call_tool.assert_called_once()

    def run_feed(self, feed):
        run, _ = feeds.claim(feed.pk, force=True)
        return feeds.execute(run.pk)

    def test_preview_approval_and_scheduled_upsert_without_model(self):
        job = self.preview()
        self.assertFalse(KnowledgeFeed.objects.exists())
        self.assertEqual(self.server.call_tool.call_count, 3)
        self.assertRegex(self.server.call_tool.call_args_list[0].args[1]["from"], r"^\d{4}-\d\d-\d\d$")
        self.assertEqual(self.server.call_tool.call_args.args, ("detail", {"warehouse": "WH1", "id": "B"}))
        data = self.client.get(reverse("kb:connector_status", args=[job.pk])).json()["job"]
        self.assertEqual(data["mcp_tools"], ["find", "detail"])
        self.assertNotIn("mcp_validation", data["preview"])
        self.assertFalse(data["download_url"])
        self.assertEqual(self.client.get(reverse("kb:connector_download", args=[job.pk])).status_code, 404)
        feed = collector_api.approve(user=self.user, job=job, run_now=False)
        with patch("kb.agent._get_llm", side_effect=AssertionError("No LLM during scheduled run")):
            for price in (45, 70):
                self.price = price
                run = self.run_feed(feed)
                self.assertEqual(run.status, "completed", run.error)
                self.assertEqual(feed.tracker_rows.count(), 2)
                self.assertEqual({str(row.values["金额"]) for row in feed.tracker_rows.all()}, {str(price)})
        self.assertNotIn(self.secret, str(feed.adapter_spec))
        self.assertEqual(self.server.call_tool.call_count, 9)

    def test_one_owner_two_connections_keep_kbs_tools_and_credentials_separate(self):
        from unittest.mock import MagicMock

        profile = reverse("accounts:mcp_connections")
        stock_url, stock_secret = "https://stock.example.test/mcp", "stock-bearer-value"
        stock_client = MagicMock()
        stock_server = stock_client.__enter__.return_value
        stock_server.list_tools.return_value = [
            {"name": "stock", "annotations": {"readOnlyHint": True}, "inputSchema": {"type": "object"}}]
        stock_server.call_tool.return_value = [{"id": "A", "qty": 8}]

        def connect(url, *, headers, **options):
            token, client = {self.conn.url: (self.secret, self.transport.return_value),
                             stock_url: (stock_secret, stock_client)}[url]
            self.assertEqual(headers, {"Authorization": "Bearer " + token})
            return client

        self.transport.side_effect = connect
        with patch("kb.mcp_client.MCPClient", self.transport):
            saved = self.client.post(profile, {"action": "save", "name": "库存系统", "url": stock_url,
                                               "mcp_token": stock_secret, "tools": ["stock"]},
                                     HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(saved.status_code, 200, saved.content)
        stock = PersonalMCPConnection.objects.get(user=self.user, url=stock_url)
        connections = self.client.get(reverse("kb:mcp_connections")).json()["connections"]
        self.assertEqual({c["id"]: c["tools"] for c in connections},
                         {self.connection_id: ["find", "detail"], str(stock.pk): ["stock"]})

        orders = collector_api.approve(user=self.user, job=self.preview(), run_now=False)
        created = self.post("connector_create", {"prompt": "每天同步库存", "mcp_connection": str(stock.pk)})
        self.assertEqual(created.status_code, 202, created.content)
        mapping = {**MAPPING, "name": "库存", "id_paths": ["id"], "body_fields": [{"label": "库存", "path": "qty"}]}
        model = FakeModel([call("list_mcp_tools"), call("probe_mcp", {"steps": [{"tool": "stock"}]}, "probe"),
                           call("show_data_preview", {"spec": mapping}, "preview")])
        with patch("kb.agent._get_llm", return_value=model):
            job = connector_agent.run(created.json()["job"]["id"])
        self.assertEqual(job.status, "ready", job.error)
        inventory = collector_api.approve(user=self.user, job=job, run_now=False)
        self.assertNotEqual(orders.kb_id, inventory.kb_id)
        for feed, connection in ((orders, self.conn), (inventory, stock)):
            self.assertEqual(feed.created_by_id, self.user.pk)
            self.assertEqual(feed.kb.created_by_id, self.user.pk)
            self.assertEqual(feed.adapter_spec["mcp_connection"], str(connection.pk))
            self.assertEqual(feed.url, connection.url)
            self.assertEqual([s["tool"] for s in feed.adapter_spec["mcp"]["steps"]], connection.allowed_tools)
            self.assertEqual(self.run_feed(feed).status, "completed")
            for secret in (self.secret, stock_secret):
                self.assertNotIn(secret, str(feed.adapter_spec) + str(model.messages))
        self.assertEqual(orders.tracker_rows.count(), 2)
        self.assertEqual(str(orders.tracker_rows.get(external_id="A").values["金额"]), "45")
        self.assertEqual(str(inventory.tracker_rows.get().values["库存"]), "8")

        removed = self.client.post(profile, {"action": "delete", "connection_id": self.connection_id},
                                   HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(removed.status_code, 200)
        self.transport.reset_mock()
        stock_server.call_tool.reset_mock()
        self.assertEqual(self.run_feed(orders).status, "failed")
        self.transport.assert_not_called()
        stock_server.call_tool.return_value = [{"id": "A", "qty": 12}]
        self.assertEqual(self.run_feed(inventory).status, "completed")
        stock_server.call_tool.assert_called_once_with("stock", {})
        self.assertEqual(str(inventory.tracker_rows.get().values["库存"]), "12")

    def test_cursors_only_advance_on_success_and_revocation_stops_queries(self):
        mapping = {**MAPPING, "records_path": "/orders", "id_paths": ["id"], "next_cursor_path": "next",
                   "cursor_param": "after", "body_fields": [{"label": "编号", "path": "id"}]}
        job = self.preview(STEPS[:1], mapping)
        feed = collector_api.approve(user=self.user, job=job, run_now=False)
        run = self.run_feed(feed)
        self.assertEqual(run.status, "completed", run.error)
        feed.refresh_from_db()
        self.assertEqual(feed.cursor, "cursor-1")
        self.server.call_tool.side_effect = ValueError("upstream unavailable")
        self.assertEqual(self.run_feed(feed).status, "failed")
        self.assertEqual(self.server.call_tool.call_args.args[1]["after"], "cursor-1")
        feed.refresh_from_db()
        self.assertEqual(feed.cursor, "cursor-1")
        self.server.call_tool.side_effect = self.serve
        self.run_feed(feed)
        feed.refresh_from_db()
        self.assertEqual(feed.cursor, "cursor-2")
        self.server.call_tool.reset_mock()
        self.conn.allowed_tools = ["detail"]
        self.conn.save()
        self.assertEqual(self.run_feed(feed).status, "failed")
        self.conn.delete()
        with self.assertRaisesRegex(ValueError, "连接不可用"):
            fetch_batch(feed)
        self.server.call_tool.assert_not_called()

    def test_authorization_and_failed_proof_prevent_publish(self):
        job = self.preview()
        changed = deepcopy(job.spec)
        changed["mcp"]["steps"][0]["arguments"]["state"] = "all"
        with self.assertRaisesRegex(ValueError, "试采"):
            verify(job, changed, job.preview["mcp_validation"])
        self.conn.name = "更新后的连接"
        self.conn.save()
        with self.assertRaisesRegex(ValueError, "试采"):
            collector_api.approve(user=self.user, job=job, run_now=False)
        self.assertFalse(KnowledgeFeed.objects.exists())
        with self.assertRaises(ValueError):
            bind_spec(job, {**job.spec, "url": "https://elsewhere.example.test"})
        with self.assertRaises(ValueError):
            check_spec(job, {**job.spec, "source_type": "api"})
        with self.assertRaises(ValueError):
            check_spec(job, {**job.spec, "mcp": {"steps": [{"tool": "unknown"}]}})

    def test_restricted_catalog_cross_account_and_step_limits(self):
        job = self.draft()
        self.server.list_tools.return_value[0]["description"] = "X" * 598 + self.secret
        self.server.list_tools.return_value[0]["inputSchema"]["properties"] = {"Y" * 25000: {"type": "string"}}
        catalog = discover(job, lambda: None)
        self.assertEqual([t["name"] for t in catalog["tools"]], ["find", "detail"])
        self.assertLess(len(json.dumps(catalog)), 24000)
        self.assertNotIn("Xse", str(catalog))
        for bad in ([{"tool": "find", "arguments": {"token": self.secret}}],
                    [{"tool": "find", "arguments": {"id": {"$step": 1}}}],
                    [{"tool": "find"}] * 9, [{"tool": "find", "for_each": {"step": 1}}]):
            with self.assertRaises(ValueError):
                validate_steps(bad)
        other = get_user_model().objects.create_user("second", is_staff=True, is_superuser=True)
        self.client.force_login(other)
        self.assertEqual(self.client.get(reverse("kb:mcp_connections")).json()["connections"], [])
        self.assertEqual(self.post("connector_create", {"prompt": "采购", "mcp_connection": self.connection_id}).status_code, 400)
        self.client.force_login(self.user)
        connections = self.client.get(reverse("kb:mcp_connections")).json()["connections"]
        self.assertEqual(connections, [{"name": self.conn.name, "id": self.connection_id, "tools": ["find", "detail"]}])
        self.server.list_tools.return_value[1]["annotations"] = {"readOnlyHint": False}
        with self.assertRaises(ValueError):
            execute_steps(self.user, self.conn, STEPS)
        self.server.call_tool.assert_not_called()

    def test_large_fanout_missing_fields_and_permission_changes_stop_mid_query(self):
        self.server.call_tool.side_effect = lambda *args: {"orders": [{"id": "A"}] * 100}
        with self.assertRaisesRegex(ValueError, "100 次"):
            execute_steps(self.user, self.conn, STEPS)
        self.assertEqual(self.server.call_tool.call_count, 1)
        self.server.call_tool.side_effect = lambda *args: {"orders": [{"id": "Y" * 70000}], "site":"WH"}
        with self.assertRaisesRegex(ValueError, "64 KB"):
            execute_steps(self.user, self.conn, STEPS)
        self.assertEqual(self.server.call_tool.call_count, 2)

        def revoke(name, args):
            self.conn.allowed_tools = []
            self.conn.save()
            return self.serve(name, args)

        self.server.call_tool.side_effect = revoke
        with self.assertRaises(ValueError):
            execute_steps(self.user, self.conn, STEPS)
        self.assertEqual(self.server.call_tool.call_count, 3)

    def test_schedule_edit_and_resume_preserve_source_and_ownership(self):
        job = self.preview()
        feed = collector_api.approve(user=self.user, job=job, run_now=False)
        state_url = reverse("kb:feed_state")
        tasks = self.client.get(state_url, {"center": 1}).json()["tasks"]
        self.assertEqual(tasks[0]["source_type"], "mcp")
        body = {"action": "update", "id": str(feed.pk), "cron": "0 10 * * *", "mode": "pull", "write_mode": "upsert"}
        response = self.post("feed_action", body)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["feed"]["mcp_name"], self.conn.name)
        feed.refresh_from_db()
        self.assertEqual(feed.cron, body["cron"])
        self.assertEqual(feed.url, self.conn.url)
        self.assertEqual(feed.adapter_spec["mcp"]["steps"], STEPS)
        for payload in ({"mode": "push"}, {"authentication": {"type": "none"}}, {"url": "https://other.example.org"}):
            self.assertEqual(self.post("feed_action", {**body, **payload}).status_code, 400)
        self.assertEqual(self.post("connector_credentials", {}, job.pk).status_code, 400)
        self.assertEqual(self.post("connector_refine", {"feedback": "换地址", "api_url": "https://other.example.org"}, job.pk).status_code, 400)
        resumed = self.post("connector_clear_context", {"feed": str(feed.pk)})
        self.assertEqual(resumed.status_code, 200, resumed.content)
        self.assertNotIn(self.conn.url, resumed.content.decode())
        root = ConnectorDraft.objects.filter(feed=feed, status="enabled").latest("created_at")
        self.assertEqual(root.mcp_connection_id, self.conn.pk)
        child = collector_api.refine_draft(user=self.user, job=root, requirement="改为每天11点执行")
        self.assertEqual(child.mcp_connection_id, self.conn.pk)
        self.preview(mapping={**MAPPING, "cron": "0 11 * * *"}, job=child)
        self.client.force_login(get_user_model().objects.create_user("manager", is_staff=True, is_superuser=True))
        with patch("kb.feed_views.start_async") as start:
            denied = self.post("feed_action", {"id": str(feed.pk), "action": "run"})
            self.assertEqual(denied.status_code, 403)
            start.assert_not_called()
