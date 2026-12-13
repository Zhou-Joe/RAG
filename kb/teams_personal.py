"""Poll personal Teams accounts. Only the signed-in sender can invoke their own EnGenie."""
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.db import close_old_connections

from accounts.models import PersonalTeamsConnection
from accounts.teams_link import PERSONAL_CHANNEL
from . import teams_owner, teams_signin

logger = logging.getLogger(__name__)


def active():
    return PersonalTeamsConnection.objects.filter(
        user__is_active=True, linked_at__isnull=False, object_id__isnull=False,
    ).exclude(chats=[])


class PersonalChannel(teams_owner.Channel):
    def __init__(self, connection, teams=None, chat=None):
        super().__init__(teams=teams, chat=chat)
        self.connection = connection
        self.trigger = re.compile(
            rf"^\s*hi[\s,，]+@?{re.escape(self.name)}(?![A-Za-z0-9_])[\s,，:：!！.。-]*", re.I)

    def address(self, chat, sender, owner):
        if sender == owner == str(self.connection.object_id) and chat in self.connection.chats:
            # A server-generated session id distinguishes the assistant from its sender.
            return PERSONAL_CHANNEL, str(self.connection.session_key)

    def _current(self):
        conn = self.connection
        return active().filter(pk=conn.pk, user_id=conn.user_id, session_key=conn.session_key,
                               object_id=conn.object_id, linked_at=conn.linked_at)

    def _verified(self, fresh=False):
        self.owner = teams_signin.identity(fresh=fresh)
        return (self.owner.get("object_id") == str(self.connection.object_id)
                and self.owner.get("account") == self.connection.account)

    def _advance(self, chat, mid):
        # A second process polling the same connection must not reply twice. Do
        # not save the model: updating updated_at here would also reset history.
        conn = self.connection
        cursors = {**conn.cursors, chat: str(mid)}
        if not self._current().filter(updated_at=conn.updated_at, cursors=conn.cursors).update(cursors=cursors):
            return False
        conn.cursors = cursors
        return True

    def poll_once(self):
        conn = self._current().first()
        if not conn:
            return 0
        self.connection = conn
        with teams_signin.personal_session(conn.session_key):
            if not self._verified():
                return 0
        answered = 0
        for chat in conn.chats:
            # A long answer in an earlier chat may have outlived this watch list.
            if not self._current().filter(updated_at=conn.updated_at).exists():
                return answered
            seen = conn.cursors.get(chat)
            if not (isinstance(seen, str) and seen.isdigit()):
                if not self._advance(chat, int(teams_owner.time.time() * 1000)):
                    return answered
                continue
            since = datetime.fromtimestamp(int(seen) / 1000, timezone.utc) - timedelta(seconds=1)
            with teams_signin.personal_session(conn.session_key):
                messages = self.teams.messages_since(chat, since)
            newest = seen
            for message in messages:
                mid = str(message["id"])
                if int(mid) <= int(newest):
                    continue
                newest = mid
                # Ordinary traffic needs one cursor write per batch. Claim an invocation
                # before asking the model so a restart cannot publish a second reply.
                if not self.trigger.match(str(message.get("content") or "")):
                    continue
                if not self._advance(chat, mid):
                    return answered
                try:
                    answered += bool(self.handle(chat, message))
                except Exception as exc:
                    logger.warning("Teams 个人提问处理失败（%s）", type(exc).__name__)
            if newest != conn.cursors[chat] and not self._advance(chat, newest):
                return answered
        return answered

    def post(self, chat, text):
        # A user may have signed out, switched account or removed the chat while the LLM ran.
        with teams_signin.personal_session(self.connection.session_key):
            if not self._verified(fresh=True):
                return None
            watched = self._current().filter(updated_at=self.connection.updated_at).values_list("chats", flat=True).first()
            if chat in (watched or ()):
                return super().post(chat, text)


def _poll(channel):
    close_old_connections()
    try:
        return channel.poll_once()
    except teams_signin.NotSignedIn:
        return 0
    except Exception as exc:
        logger.warning("Teams 个人账号本轮检查失败（%s）", type(exc).__name__)
        return 0
    finally:
        close_old_connections()


def run(once=False):
    """Keep each user's conversation history in its own loop, never polling a session concurrently."""
    channels, pending = {}, {}
    try:
        with ThreadPoolExecutor(max_workers=min(8, settings.LLM_MAX_CONCURRENT_ANSWERS)) as pool:
            while True:
                close_old_connections()
                current = {conn.session_key: conn for conn in active()}
                for key in list(pending):
                    if pending[key].done():
                        pending.pop(key).result()
                for key in channels.keys() - current.keys() - pending.keys():
                    channels.pop(key).loop.close()
                for key, conn in current.items():
                    if key not in channels:
                        channels[key] = PersonalChannel(conn)
                    if key not in pending:
                        pending[key] = pool.submit(_poll, channels[key])
                if once:
                    return sum(task.result() for task in pending.values())
                time.sleep(settings.TEAMS_OWNER_POLL)
    finally:
        for channel in channels.values():
            channel.loop.close()
