"""Exercise normal chat without starting any real collection or delivery."""
import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from kb.browser_runtime import launch_options
from kb.models import ChatAutomation, ConnectorDraft, Conversation, Message


class InlineTaskBrowserTests(StaticLiveServerTestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("chat-inline")
        self.client.force_login(self.user)

    @contextmanager
    def chat(self):
        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_options())
            try:
                page = browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
                page.set_default_timeout(6000)
                page.context.add_cookies([{"name": settings.SESSION_COOKIE_NAME,
                                           "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                                           "url": self.live_server_url}])
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                yield page
                self.assertFalse(errors, errors)
            finally:
                browser.close()

    @staticmethod
    def card(*, combined=False):
        key = str(uuid.uuid4())
        card = {"inline": True, "answer": 42, "kind": "collect_deliver", "draft": key,
                "status_url": reverse("kb:connector_status", args=[key])}
        if combined:
            card["next_url"] = reverse("kb:chat_collection_delivery", args=[42, key])
        return card

    def test_collection_then_conditional_digest_needs_two_explicit_approvals_in_chat(self):
        collection = self.card(combined=True)
        delivery = self.card()
        writes = []
        tokens = []
        source = {"id": collection["draft"], "status": "ready",
                  "spec": {"name": "库存", "cron": "0 8 * * *", "url": "https://example.com/data?key=hidden",
                           "body_fields": [{"label": "库存"}]},
                  "preview": {"valid": True, "items": 1, "preview": [{"fields": {"库存": 7}}]}}
        report = {"id": delivery["draft"], "status": "ready",
                  "spec": {"kind": "report", "title": "缺货预警", "digest": {"enabled": True},
                           "trigger": {"condition": {"field": "库存", "op": "lt", "value": 10}},
                           "schedule": {"cron": "0 9 * * *"}, "delivery": {"kind": "wechat"}},
                  "preview": {"valid": True, "digest_preview": {"text": "库存只有 7 件"}}}

        def status(route):
            path = urlsplit(route.request.url).path
            job = source if path.startswith(collection["status_url"]) else report
            if route.request.method == "POST":
                writes.append(path)
                tokens.append(route.request.headers.get("x-csrftoken"))
                if path == collection["next_url"]:
                    return route.fulfill(json={"ok": True, "automation": delivery})
                job.update(status="enabled", first_run={"status": "completed"})
                return route.fulfill(json={"ok": True})
            return route.fulfill(json={"ok": True, "job": job})

        with self.chat() as page:
            page.route("**/kb/feeds/builder/**", status)
            page.route("**/kb/chat/automations/**", status)
            page.route("**/kb/stream/", lambda route: route.fulfill(
                content_type="text/event-stream", body='event: token\ndata: {"text":"可以预览采集结果。"}\n\n'
                f'event: automation\ndata: {json.dumps(collection)}\n\nevent: done\ndata: {{}}\n\n'))
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1}))
            page.locator("#input").fill("每天采集库存，低于 10 件就发微信摘要")
            page.locator("#sendBtn").click()
            card = page.locator(".chat-task-inline")
            expect(card).to_contain_text("每天 08:00")
            expect(card).not_to_contain_text("key=hidden")
            card.locator("summary").click()
            expect(card.locator("dd")).to_have_text("7")
            self.assertFalse(writes)
            page.locator("#input").fill("保留我的草稿")
            card.get_by_role("button", name="启用采集并生成投递预览").click()
            expect(card).to_contain_text("缺货预警")
            expect(card).to_contain_text("个人微信")
            expect(card).to_contain_text("库存 小于 10")
            expect(card).to_contain_text("库存只有 7 件")
            self.assertEqual(writes, [collection["status_url"] + "enable/", collection["next_url"]])
            self.assertTrue(card.evaluate("e => e.scrollWidth <= e.clientWidth"))
            card.get_by_role("button", name="确认启用投递").click()
            expect(card).to_contain_text("已启用")
            self.assertEqual(writes[-1], delivery["status_url"] + "enable/")
            self.assertTrue(all(tokens))
            expect(page.locator("#input")).to_have_value("保留我的草稿")
            expect(page.locator("#chatTaskFrame iframe")).to_have_count(0)

    def test_restoring_cards_only_reads_latest_and_never_starts_delivery(self):
        old = self.card()
        current = self.card(combined=True)
        messages = []
        for card in [dict(old, inline_latest=False), current]:
            messages.extend([{"role": "user", "content": "更新采集要求"},
                             {"role": "ai", "content": "采集设置", "automation": card}])
        requests = []

        def status(route):
            requests.append((route.request.method, urlsplit(route.request.url).path))
            route.fulfill(json={"ok": True, "job": {"id": current["draft"], "status": "enabled",
                                                    "first_run": {"status": "completed"},
                                                    "spec": {"name": "库存"}, "preview": {}}})

        with self.chat() as page:
            page.route("**/kb/feeds/builder/**", status)
            page.route("**/kb/chat/automations/**", status)
            page.route("**/kb/conv/demo/messages/", lambda r: r.fulfill(json={"messages": messages, "title": "库存"}))
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1, "conv": "demo"}))
            cards = page.locator(".chat-task-inline")
            expect(cards.first).to_contain_text("已被新版本替代")
            expect(cards.first.locator("button")).to_have_count(0)
            expect(cards.last.get_by_role("button", name="生成投递预览")).to_be_visible()
            self.assertEqual(requests, [("GET", current["status_url"])])

    def test_rejected_credentials_do_not_return_to_the_composer_or_draft(self):
        with self.chat() as page:
            page.route("**/kb/stream/", lambda r: r.fulfill(
                status=400, json={"message": "请在授权设置中填写密钥。", "code": "credential_in_chat"}))
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1}))
            page.locator("#input").fill("api_key=example-not-secret")
            page.locator("#sendBtn").click()
            expect(page.locator("#chatAttachmentError")).to_contain_text("授权设置")
            expect(page.locator(".chat-retry-draft")).to_have_count(0)
            expect(page.locator("#input")).to_have_value("")
            expect(page.locator("#messages")).not_to_contain_text("example-not-secret")
            self.assertNotIn("example-not-secret", page.evaluate("JSON.stringify(sessionStorage)"))

    def test_follow_up_in_advanced_editor_is_stoppable_from_the_original_chat(self):
        thread = Conversation.objects.create(user=self.user, thread_id="inline-task", title="每日库存")
        Message.objects.create(conversation=thread, role="user", content="每天同步库存")
        msg = Message.objects.create(conversation=thread, role="ai", content="正在准备采集")
        job = ConnectorDraft.objects.create(user=self.user, created_via="chat", retain_context=True,
                                            prompt="每天同步库存", status="needs_info", questions=["同步哪些仓库？"])
        action = ChatAutomation.objects.create(answer=msg, inline=True, kind="collect", draft=job)
        with self.chat() as page, patch("kb.collector_api.start_async") as run:
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1, "conv": thread.thread_id}))
            card = page.locator(".chat-task-inline")
            expect(card).to_contain_text("同步哪些仓库？")
            card.get_by_role("button", name="任务详情").click()
            task = page.frame_locator("#chatTaskFrame iframe")
            task.locator("#connectorPrompt").fill("仅上海仓库")
            task.locator("#connectorSend").click()
            expect(task.locator(".cx-turn")).to_have_count(2)
            page.locator("#chatTaskBack").click()
            card.get_by_role("button", name="停止生成").click()
            expect(card).to_contain_text("已停止")
            run.assert_called_once()
            page.reload()
            expect(card).to_contain_text("已停止")
        action.refresh_from_db()
        self.assertEqual(action.draft.parent_id, job.pk)
        self.assertEqual(action.draft.status, "cancelled")

    def test_access_settings_revalidate_in_place_without_pasting_into_chat(self):
        thread = Conversation.objects.create(user=self.user, thread_id="access", title="每日库存")
        Message.objects.create(conversation=thread, role="user", content="每天同步库存")
        msg = Message.objects.create(conversation=thread, role="ai", content="请补充凭据")
        job = ConnectorDraft.objects.create(user=self.user, created_via="chat", retain_context=True,
                                            prompt="每天同步库存", status="needs_info", api_url="https://example.com/items")
        action = ChatAutomation.objects.create(answer=msg, inline=True, kind="collect", draft=job)
        token = "synthetic-example-for-test"
        with TemporaryDirectory() as root, self.settings(DATA_DIR=Path(root)), self.chat() as page, \
                patch("kb.collector_api.start_async") as run:
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1, "conv": thread.thread_id}))
            card = page.locator(".chat-task-inline")
            page.locator("#input").fill("只看本周")
            card.get_by_role("button", name="访问设置").click()
            dialog = page.locator(".chat-task-access")
            expect(dialog.locator("[data-source-url]")).to_have_value(job.api_url)
            dialog.locator("[data-auth-type]").first.select_option("bearer")
            dialog.locator("[data-auth-token]:visible").fill(token)
            dialog.get_by_role("button", name="保存并重新验证").click()
            expect(dialog).to_have_count(0)
            expect(card).to_contain_text("生成中")
            expect(page.locator("#input")).to_have_value("只看本周")
            self.assertNotIn(token, page.evaluate("JSON.stringify(sessionStorage)"))
            expect(page.locator("#messages")).not_to_contain_text(token)
            run.assert_called_once()
        action.refresh_from_db()
        self.assertIsNotNone(action.draft.credential_id)
        self.assertNotIn(token, action.draft.feedback)
        self.assertNotIn(token, action.draft.prompt)
        self.assertEqual(thread.messages.count(), 2)

    def test_mcp_and_incomplete_report_never_offer_source_credentials(self):
        card = self.card()
        data = {"id": card["draft"], "status": "needs_info", "mcp_connection": str(uuid.uuid4()),
                "questions": ["选择哪个数据源？"], "credential_url": "/invalid/"}
        with self.chat() as page:
            page.route("**/kb/feeds/builder/**", lambda route: route.fulfill(json={"ok": True, "job": data}))
            page.route("**/kb/stream/", lambda route: route.fulfill(
                content_type="text/event-stream", body=f'event: automation\ndata: {json.dumps(card)}\n\nevent: done\ndata: {{}}\n\n'))
            page.goto(self.live_server_url + reverse("kb:ask", query={"embed": 1}))
            page.locator("#input").fill("从 MCP 同步库存")
            page.locator("#sendBtn").click()
            latest = page.locator(".chat-task-inline").last
            expect(latest).to_contain_text("选择哪个数据源")
            expect(latest).not_to_contain_text("访问设置")
            data.update(status="ready", mcp_connection=None, spec={}, report_only=True, preview={"valid": True})
            page.locator("#input").fill("加一个日报")
            page.locator("#sendBtn").click()
            expect(latest).to_contain_text("请补充投递时间或触发条件")
            expect(latest).not_to_contain_text("访问设置")
            expect(latest).not_to_contain_text("启用")

    def test_typed_request_and_url_use_real_chat_stream_then_start_delivery_preview(self):
        """Exercise the SSE and card endpoints together. Only inference and collection are simulated."""
        import socket
        from threading import Thread
        from unittest.mock import AsyncMock
        import uvicorn
        from django.contrib.staticfiles.handlers import ASGIStaticFilesHandler
        from django.core.asgi import get_asgi_application
        from langchain_core.messages import AIMessage
        from kb.models import FeedReportPlan, FeedRun, KnowledgeFeed

        listener = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        origin = f"http://localhost:{listener.getsockname()[1]}"
        # The background chat producer needs an ASGI event loop across response frames.
        server = uvicorn.Server(uvicorn.Config(ASGIStaticFilesHandler(get_asgi_application()),
                                               lifespan="off", log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        llm = AsyncMock()
        llm.ainvoke.side_effect = [AIMessage(content=json.dumps({"action": a, "deliver": True}))
                                   for a in ("collect", "continue")]

        def preview(pk):
            job = ConnectorDraft.objects.get(pk=pk)
            if job.report_only:
                job.spec = {"kind": "report", "title": "缺货提醒", "digest": {"enabled": True},
                            "delivery": {"kind": "wechat"}, "schedule": {"mode": "cron", "cron": "0 8 * * *"},
                            "trigger": {"condition": {"field": "库存", "op": "lt", "value": 10}}}
                job.preview = {"valid": True, "items": 1, "digest_preview": {"text": "上海仓只有 7 件轴承。"}}
            else:
                job.spec = {"url": job.api_url, "name": "备件库存", "body_fields": [{"label": "库存"}],
                            "cron": "0 8 * * *"}
                job.preview = {"valid": True, "items": 1, "preview": [{"fields": {"库存": 7}}]}
            job.status = "ready"
            job.save()

        self.enterContext(self.settings(FEED_REPORT_PUBLIC_BASE="https://app.example.test"))
        self.enterContext(patch("kb.config.llm_settings", return_value={"qa_enhance": False}))
        self.enterContext(patch("kb.agent._get_llm", return_value=llm))
        self.enterContext(patch("kb.collector_api.start_async", side_effect=preview))
        self.enterContext(patch("kb.collector_api.check_spec", side_effect=lambda job, spec: spec))
        self.enterContext(patch("kb.collector_api.start_feed",
                                side_effect=lambda pk: FeedRun.objects.filter(pk=pk).update(status="completed")))
        with self.chat() as page:
            page.goto(origin + reverse("kb:ask", query={"embed": 1}))
            page.locator("#input").fill("每天早上八点采集备件库存，低于 10 件就通过微信发我摘要")
            page.locator("#sendBtn").click()
            expect(page.locator("#messages")).to_contain_text("API 地址")
            page.locator("#input").fill("https://inventory.example.test/stock")
            page.locator("#sendBtn").click()
            card = page.locator(".chat-task-inline")
            expect(card).to_contain_text("备件库存")
            card.get_by_role("button", name="启用采集并生成投递预览").click()
            expect(card).to_contain_text("缺货提醒")
            expect(card).to_contain_text("7 件轴承")
            expect(page.locator("#chatTaskFrame iframe")).to_have_count(0)
        self.assertEqual(KnowledgeFeed.objects.count(), 1)
        self.assertEqual(ConnectorDraft.objects.count(), 2)
        self.assertFalse(FeedReportPlan.objects.filter(enabled=True).exists())
