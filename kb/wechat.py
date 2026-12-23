"""Outbound iLink long-poll worker. One reader per verified personal WeChat connection."""
import asyncio
import hashlib
import logging
import time
from uuid import uuid4

from asgiref.sync import sync_to_async
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from accounts.models import WeChatConnection
from . import wechat_ilink as ilink
from .wechat_chat import ReceiverChat, WeChatChat
from .wechat_connection import (LEASE, CredentialKeyReadError, InvalidBinding, active_connections,
                                deployment_allows, enabled, expire_pending, invalidate, seal, unseal)

logger = logging.getLogger(__name__)
DISCOVERY_INTERVAL = 5
SEEN_WINDOW = 512
REPLY_LIMIT = 3500
TEXT_ONLY = "目前微信接入支持文字提问。请把问题写成文字发给我。"


def _connected():
    return active_connections()


def _question(link, msg):
    """Never route by nickname, group, or a recipient chosen from message text."""
    if not isinstance(msg, dict) or msg.get("message_type") != 1 or msg.get("group_id"):
        return None
    if msg.get("from_user_id") != link.peer_id or msg.get("to_user_id") not in (None, "", link.bot_id):
        return None
    if msg.get("message_state") == 1:  # incomplete streaming item
        return None
    context = msg.get("context_token")
    mid = msg.get("message_id") or msg.get("client_id") or msg.get("seq")
    if type(mid) not in (str, int) or not str(mid).strip() or not isinstance(context, str) or not context.strip():
        return None
    created = msg.get("create_time_ms")
    if created:
        try:
            if link.enabled_since and int(created) < int(link.enabled_since.timestamp() * 1000):
                return None
            if int(created) < int(link.linked_at.timestamp()) * 1000:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
    items = msg.get("item_list")
    if not isinstance(items, list) or not items:
        return None
    texts = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == 1:
            part = item.get("text_item")
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                texts.append(part["text"].strip())
    return str(mid), context, "\n".join(texts).strip()


def _parts(text):
    """Split long answers on paragraphs, retaining the original WeChat reply context."""
    while len(text) > REPLY_LIMIT:
        split = text.rfind("\n", REPLY_LIMIT // 2, REPLY_LIMIT)
        size = split + 1 if split >= 0 else REPLY_LIMIT
        yield text[:size]
        text = text[size:]
    if text:
        yield text


class Listener:
    def __init__(self, session_key, chat, client):
        self.key = session_key
        self.chat = chat
        self.client = client
        self.owner = uuid4()

    def _owned(self):
        return _connected().filter(session_key=self.key, lease_owner=self.owner, lease_until__gt=timezone.now())

    async def _claim(self):
        now = timezone.now()
        return await _connected().filter(session_key=self.key).filter(
            Q(lease_until__isnull=True) | Q(lease_until__lte=now)
        ).aupdate(lease_owner=self.owner, lease_until=now + LEASE)

    async def _renew(self, task):
        while True:
            await asyncio.sleep(25)
            try:
                if await self._owned().aupdate(lease_until=timezone.now() + LEASE):
                    continue
            except Exception as exc:
                logger.warning("微信连接续期失败（%s）", type(exc).__name__)
            task.cancel()
            return

    async def _process(self, link, config, msg):
        question = _question(link, msg)
        if not question:
            return 0
        mid, context, text = question
        digest = hashlib.sha256(f"{self.key}:{mid}".encode()).hexdigest()
        if digest in link.seen:
            return 0
        # Claim before model/tool use. Do not repeat an operation or a send
        # of uncertain outcome after a restart or iLink redelivery.
        seen = [*link.seen, digest][-SEEN_WINDOW:]
        from .wechat_reports import remember_context
        updated = config.copy()
        remember_context(updated, context, msg.get("create_time_ms"))
        encrypted = await sync_to_async(seal)(link, updated)
        if not await self._owned().filter(seen=link.seen).aupdate(seen=seen, encrypted_config=encrypted):
            return 0
        config.update(updated)
        link.seen = seen
        answer = await self.chat(self.key, link.peer_id, mid, text) if text else TEXT_ONLY
        if not answer:
            return 0
        for index, part in enumerate(_parts(answer)):
            if not part.strip():
                continue
            if not await self._owned().filter(bot_id=link.bot_id, peer_id=link.peer_id).aexists():
                return 0
            try:
                await asyncio.to_thread(ilink.send_text, config["token"], config["base"], link.peer_id,
                                        context, part, f"engenie-{digest[:24]}-{index}")
            except ilink.SessionExpired:
                raise
            except ilink.ILinkError:
                await self._owned().aupdate(last_error="send")
                return 0
        await self._owned().aupdate(last_error="")
        return 1

    async def poll(self):
        link = await self._owned().afirst()
        if not link:
            return None
        try:
            config = await sync_to_async(unseal)(link)
            if config.get("bot") != link.bot_id or config.get("peer") != link.peer_id:
                raise InvalidBinding
        except InvalidBinding:
            await sync_to_async(invalidate)(self._owned(), reason="key")
            return None
        batch = await ilink.get_updates(config["token"], config["base"], config["cursor"], client=self.client)
        if not await self._owned().aupdate(last_seen=timezone.now(),
                                           last_error="send" if link.last_error == "send" else ""):
            return None
        count = 0
        previous = config.get("reply_at")
        for msg in batch["msgs"]:
            count += await self._process(link, config, msg)
        cursor = batch.get("get_updates_buf")
        if cursor and cursor != config["cursor"]:
            config["cursor"] = cursor
            encrypted = await sync_to_async(seal)(link, config)
            await self._owned().aupdate(encrypted_config=encrypted)
        if config.get("reply_at") != previous:
            from .wechat_reports import flush
            try:
                await asyncio.to_thread(flush, link.user_id)
            except Exception as exc:
                logger.warning("微信报告补发未完成（%s）", type(exc).__name__)
        return count

    async def run(self, once=False):
        if not await self._claim():
            return 0
        renewal = asyncio.create_task(self._renew(asyncio.current_task()))
        count = failures = 0
        try:
            while True:
                started = time.monotonic()
                try:
                    answered = await self.poll()
                    if answered is None:
                        break
                    count += answered
                    failures = 0
                except ilink.SessionExpired:
                    await sync_to_async(invalidate)(self._owned(), reason="expired")
                    break
                except (ilink.ILinkError, CredentialKeyReadError) as exc:
                    failures = min(failures + 1, 6)
                    reason = "storage" if isinstance(exc, CredentialKeyReadError) else "network"
                    if not await self._owned().aupdate(last_error=reason):
                        break
                if once:
                    break
                # Some proxies answer immediately on idle. Avoid a tight loop.
                await asyncio.sleep(max(0, 2 ** failures - (time.monotonic() - started)))
            return count
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
            await WeChatConnection.objects.filter(session_key=self.key, lease_owner=self.owner).aupdate(
                lease_owner=None, lease_until=None)


@sync_to_async
def _sessions():
    close_old_connections()
    if not enabled():
        return set()
    expire_pending()
    return set(_connected().values_list("session_key", flat=True))


async def run(once=False):
    """Use one event loop and one model concurrency limit across all accounts."""
    if not deployment_allows():
        return 0
    # The diagnostic --once process itself exits after the batch. The resident
    # receiver must never retain native search handles between questions.
    chat = WeChatChat() if once else ReceiverChat()
    tasks = {}
    async with ilink.updates_client() as client:
        try:
            while True:
                active = await _sessions()
                for key, task in list(tasks.items()):
                    if key not in active:
                        task.cancel()
                    if task.done():
                        tasks.pop(key)
                        if not task.cancelled() and task.exception():
                            logger.warning("微信消息接收失败（%s）", type(task.exception()).__name__)
                for key in active - tasks.keys():
                    tasks[key] = asyncio.create_task(Listener(key, chat, client).run(once))
                if once:
                    return sum(await asyncio.gather(*tasks.values()))
                await asyncio.sleep(DISCOVERY_INTERVAL)
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            await sync_to_async(close_old_connections)()
