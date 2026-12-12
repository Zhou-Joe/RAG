"""Microsoft Teams Socket Mode for the standalone worker. No inbound listener."""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager

logger = logging.getLogger(__name__)
_WORKERS = 4
_BACKLOG = 16
# Leave ample space in the Teams message budget for JSON escapes and the activity envelope.
_PART_SIZE = 6000


def _parts(answer):
    """Split on a line or word boundary where possible, keeping Unicode characters intact."""
    start = 0
    while start < len(answer):
        end = min(start + _PART_SIZE, len(answer))
        if end < len(answer):
            for delimiter in ("\n", " "):
                split = answer.rfind(delimiter, start + _PART_SIZE // 2, end)
                if split != -1:
                    end = split + 1
                    break
        part = answer[start:end]
        if part.strip():
            yield part
        start = end


@contextmanager
def _quiet_sdk():
    # The SDK logs raw activities, OAuth errors and WebSocket frames at some levels.
    # Keep those out of the worker's logs even when the project enables debug logging.
    sink = logging.NullHandler()
    saved = []
    for name in ("microsoft_teams", "msal", "websockets", "httpx2", "httpcore2"):
        channel = logging.getLogger(name)
        saved.append((channel, channel.propagate, channel.level))
        channel.addHandler(sink)
        channel.propagate = False
    try:
        yield
    finally:
        for channel, propagate, level in saved:
            channel.setLevel(level)
            channel.propagate = propagate
            channel.removeHandler(sink)


async def _consume(queue, handler, message_type):
    while True:
        ctx, activity = await queue.get()
        try:
            answer = await handler(activity)
            if answer:
                for part in _parts(answer):
                    await asyncio.wait_for(ctx.send(message_type(text=part, text_format="plain")), timeout=30)
        except Exception:
            # Exception messages can contain a bot token, a message or a signed URL.
            logger.error("Teams 消息处理或回复失败。")
        finally:
            queue.task_done()


async def _listen(app, handler, message_type):
    # Keep messages in a given chat in order. Never wait for an LLM in the socket ACK path.
    queues = [asyncio.Queue(maxsize=_BACKLOG) for _ in range(_WORKERS)]

    @app.on_message
    async def receive(ctx):
        activity = ctx.activity.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_unset=True)
        conversation = activity["conversation"]["id"]
        try:
            queues[hash(conversation) % len(queues)].put_nowait((ctx, activity))
        except asyncio.QueueFull:
            # Signal failure to the SDK instead of replying to an unverified mention.
            logger.warning("Teams 消息队列已满。")
            raise RuntimeError("Teams 消息队列已满。") from None

    def disconnected(event):
        if event.terminal:
            logger.error("Teams 区域连接已停止，请检查机器人凭据和 Socket Mode 设置。")
        else:
            logger.warning("Teams 区域连接中断，SDK 正在重连。")

    app.socket_mode.events.on("ready", lambda event: logger.info("Teams Socket Mode 区域已连接。"))
    app.socket_mode.events.on("disconnected", disconnected)
    app.socket_mode.events.on("reconnected", lambda event: logger.info("Teams 区域连接已恢复。"))
    workers = [asyncio.create_task(_consume(queue, handler, message_type)) for queue in queues]
    try:
        await app.start()
    finally:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        try:
            await app.stop()
        finally:
            # App.stop closes the sockets. The two SDK HTTP pools have separate lifetimes.
            await asyncio.gather(app.http_client.http.aclose(), app.api.http.http.aclose())


async def serve(*, app_id: str, tenant_id: str, client_secret: str, handler):
    """Run until shutdown. Microsoft handles authentication, ACKs and regional reconnects."""
    if not all(value and value.strip() for value in (app_id, tenant_id, client_secret)):
        raise RuntimeError("请配置 Teams 应用 ID、租户 ID 和客户端密钥。")
    with _quiet_sdk():
        try:
            from microsoft_teams.api import MessageActivityInput
            from microsoft_teams.apps import App
        except ImportError:
            raise RuntimeError("请先安装 requirements-teams.txt 中的 Microsoft Teams SDK。") from None
        try:
            app = App(socket_mode=True, client_id=app_id, tenant_id=tenant_id, client_secret=client_secret,
                      dangerously_allow_unauthenticated_requests=False, fetch_user_token=False,
                      telemetry={"agent365": False})
            await _listen(app, handler, MessageActivityInput)
        except Exception:
            raise RuntimeError("Teams Socket Mode 无法运行，请检查凭据、机器人投递方式和出站网络。") from None
