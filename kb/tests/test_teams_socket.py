"""Run without tenant credentials. The optional SDK test injects an inbound socket frame."""

import asyncio
import logging
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, patch

from kb import teams_socket


APP_ID = "a6bbc15a-3b02-4c61-96de-76f86195d444"
TENANT = "ba3a2331-2765-43a1-88da-225441dcf825"
BOT = {"id": "28:" + APP_ID, "name": "EnGenie"}
ACTIVITY = {
    "id": "1710267349101", "channelId": "msteams", "type": "message",
    "timestamp": "2026-12-12T06:01:30Z", "serviceUrl": "https://smba.trafficmanager.net/apac/",
    "from": {"id": "29:author", "aadObjectId": "974d40b9-b061-4d17-9203-ae767e4ece50"},
    "recipient": BOT, "text": "<at>EnGenie</at> 订单状态",
    "conversation": {"id": "19:example@thread.v2", "conversationType": "groupChat", "tenantId": TENANT},
    "entities": [{"type": "mention", "mentioned": BOT, "text": "<at>EnGenie</at>"}],
    "channelData": {"tenant": {"id": TENANT}},
}


class TeamsSocketTests(IsolatedAsyncioTestCase):
    def fake_app(self):
        app = MagicMock()
        app.stop = AsyncMock()
        app.http_client.http.aclose = AsyncMock()
        app.api.http.http.aclose = AsyncMock()
        return app

    async def test_async_ack_order_ignored_prompts_and_safe_long_plain_replies(self):
        app = self.fake_app()
        ctx = MagicMock()
        ctx.activity.model_dump.side_effect = [{**ACTIVITY, "id": key} for key in ("ignore", "first", "second")]
        ctx.send = AsyncMock()
        release, done = asyncio.Event(), asyncio.Event()
        seen = []
        answer = "进展\n" * 3000 + "🔎" * 9000

        async def handler(activity):
            seen.append(activity["id"])
            if activity["id"] == "ignore":
                return None
            if activity["id"] == "first":
                await release.wait()
                return answer
            done.set()
            return "结束"

        async def start():
            receive = app.on_message.call_args.args[0]
            for _ in range(3):
                await asyncio.wait_for(receive(ctx), timeout=1)
            ctx.send.assert_not_awaited()
            release.set()
            await asyncio.wait_for(done.wait(), timeout=1)
            await asyncio.sleep(0)

        app.start = start
        await teams_socket._listen(app, handler, SimpleNamespace)
        self.assertEqual(seen, ["ignore", "first", "second"])
        parts = [call.args[0] for call in ctx.send.await_args_list]
        self.assertTrue(all(p.text_format == "plain" and len(p.text) <= 6000 for p in parts))
        self.assertEqual("".join(p.text for p in parts), answer + "结束")
        app.stop.assert_awaited_once()
        app.http_client.http.aclose.assert_awaited_once()
        app.api.http.http.aclose.assert_awaited_once()

    async def test_bounded_backlog_and_shutdown_cancels_in_flight_work(self):
        app = self.fake_app()
        ctx = MagicMock()
        ctx.activity.model_dump.return_value = ACTIVITY
        blocked, cancelled = asyncio.Event(), asyncio.Event()

        async def handler(activity):
            blocked.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        async def start():
            receive = app.on_message.call_args.args[0]
            await receive(ctx)
            await asyncio.wait_for(blocked.wait(), timeout=1)
            await receive(ctx)
            with self.assertLogs(teams_socket.logger, "WARNING"), self.assertRaises(RuntimeError):
                await receive(ctx)

        app.start = start
        with patch.object(teams_socket, "_BACKLOG", 1):
            await teams_socket._listen(app, handler, SimpleNamespace)
        self.assertTrue(cancelled.is_set())
        ctx.send.assert_not_called()
        app.stop.assert_awaited_once()

    async def test_startup_errors_and_sdk_logs_never_include_credentials(self):
        secret = "test-only-token"
        with self.assertRaisesRegex(RuntimeError, "密钥"):
            await teams_socket.serve(app_id="", tenant_id=TENANT, client_secret=secret, handler=AsyncMock())
        def fail(**kwargs):
            logging.getLogger("microsoft_teams.apps.socket_mode").error(secret)
            logging.getLogger("websockets.client").debug(secret)
            raise ValueError(secret)

        constructor = MagicMock(side_effect=fail)
        modules = {"microsoft_teams.api": SimpleNamespace(MessageActivityInput=SimpleNamespace),
                   "microsoft_teams.apps": SimpleNamespace(App=constructor)}
        with self.assertNoLogs(level=logging.DEBUG), patch.dict("sys.modules", modules), self.assertRaises(RuntimeError) as error:
            await teams_socket.serve(app_id=APP_ID, tenant_id=TENANT, client_secret=secret, handler=AsyncMock())
        self.assertNotIn(secret, str(error.exception))
        options = constructor.call_args.kwargs
        self.assertIs(options["socket_mode"], True)
        self.assertIs(options["dangerously_allow_unauthenticated_requests"], False)
        self.assertIs(options["fetch_user_token"], False)
        self.assertEqual((options["client_id"], options["tenant_id"], options["client_secret"]), (APP_ID, TENANT, secret))

    @skipUnless(find_spec("microsoft_teams"), "requires requirements-teams.txt")
    async def test_official_sdk_dispatches_real_mention_and_replies_in_the_original_chat(self):
        from microsoft_teams.api import SentActivity
        from microsoft_teams.apps.socket_mode.adapter import SocketModeAdapter
        from microsoft_teams.apps.socket_mode.types import SocketActivityEnvelope

        received, sent, acks = [], [], []
        replied = asyncio.Event()

        async def handler(activity):
            received.append(activity)
            return "结果 <at>plain</at>"

        async def outbound(api, message, ref, **kwargs):
            sent.append((ref.conversation.id, message.model_dump(mode="json", by_alias=True, exclude_none=True)))
            replied.set()
            return SentActivity(id="sent", activity_params=message)

        async def simulate(adapter, port):
            envelope = SocketActivityEnvelope(protocol_version=1, type="message", envelope_id="e1",
                                              ack_required=True, payload=ACTIVITY)
            acks.append(await adapter._handle_envelope(envelope))
            await asyncio.wait_for(replied.wait(), timeout=2)

        with patch.object(SocketModeAdapter, "start", simulate), patch(
                "microsoft_teams.apps.routing.activity_context.send_or_update_activity", outbound):
            await teams_socket.serve(app_id=APP_ID, tenant_id=TENANT, client_secret="fake", handler=handler)
        self.assertEqual([(ack.status, ack.envelope_id) for ack in acks], [(200, "e1")])
        self.assertEqual(len(received), 1)
        for key in ("id", "type", "channelId", "conversation", "recipient", "channelData", "from", "text", "entities"):
            self.assertEqual(received[0][key], ACTIVITY[key])
        self.assertEqual(sent[0][0], ACTIVITY["conversation"]["id"])
        self.assertEqual(sent[0][1]["textFormat"], "plain")
        self.assertEqual(sent[0][1]["text"], "结果 <at>plain</at>")
