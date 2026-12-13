"""Teams「共用账号」通道：用已登录账号的 teams 命令行轮询指定聊天，回答「Hi EnGenie …」。

平台 skills/teams 的接法：不注册机器人，消息以登录账号的名义发出，带「EnGenie：」文字署名。
绑定和回答沿用 Socket Mode 通道（kb/teams_chat.py），这里只换传输层：提问者是谁取自消息自带的
Entra 对象 ID。谁提问就按提问者本人的权限和记忆回答，群聊也一样，见 kb/teams_chat._scope。
"""
import asyncio
import concurrent.futures
import json
import logging
import os
import re
import tempfile
import time
from contextvars import copy_context
from datetime import datetime, timedelta, timezone
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections

from accounts.teams_link import OWNER_CHANNEL
from . import teams_chat, teams_signin

logger = logging.getLogger(__name__)
# A one-to-one chat is named after its two members; a group chat is 19:…@thread.v2.
DIRECT = re.compile(r"19:([0-9a-f-]{36})_([0-9a-f-]{36})@unq\.gbl\.spaces", re.I)
CHAT_ID = re.compile(r"^19:\S{5,200}$")
SEPARATORS = re.compile(r"[\s,;，；]+")
MAX_CHATS = 50
HINT = "共用账号通道：把命令写成「Hi {name} link 绑定码」，在与这个账号的私聊里发送。"
SELF_HINT = "这个账号自己的消息：请在站点的「Teams 共用账号」页点「把我的 EnGenie 账号绑定到这个 Teams 账号」。"


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    os.replace(tmp, path)


def clean_chats(text, strict=True):
    """Chat ids from the site page (one per line, or separated by commas). ValueError on anything else.
    A list typed in the environment (`strict=False`) keeps what it recognises: one typo must not stop every chat."""
    found = []
    for item in SEPARATORS.split(text or ""):
        item = item.strip()
        if not item:
            continue
        if not CHAT_ID.match(item):
            if strict:
                raise ValueError("无法识别的聊天 ID：%s" % item[:60])
            continue
        if item not in found:
            found.append(item)
    if len(found) > MAX_CHATS:
        if strict:
            raise ValueError("最多监听 %d 个聊天。" % MAX_CHATS)
        found = found[:MAX_CHATS]
    return found


def save_chats(text, state_dir=None):
    """Store what to watch, for the site admin. → the ids accepted; the running channel reads them on its next pass."""
    found = clean_chats(text)
    _write_json(Path(state_dir or settings.TEAMS_OWNER_STATE) / "chats.json", found)
    return found


def watched_chats(state_dir=None):
    """Chat ids to watch: what the site page saved, else the initial list from the environment."""
    try:
        with open(Path(state_dir or settings.TEAMS_OWNER_STATE) / "chats.json", encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, ValueError):
        saved = None
    if saved is None:
        return clean_chats(settings.TEAMS_OWNER_CHATS, strict=False)
    return [item for item in (saved if isinstance(saved, list) else [])
            if isinstance(item, str) and CHAT_ID.match(item)][:MAX_CHATS]


def check_chats(chats):
    """The ids in `chats` that the signed-in account cannot read now. One call to the command line each, four at a time."""
    teams = Teams()

    def readable(chat):
        return chat, bool(teams.run("message", "list", "--chat-id=" + chat, "--limit=1", timeout=20))

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        # Each CLI call must use the identity of the requesting user, also on worker threads.
        tasks = [pool.submit(copy_context().run, readable, chat) for chat in chats]
        return [chat for chat, ok in (task.result() for task in tasks) if not ok]


class Teams:
    """The AIX teams CLI as the signed-in account. One failing call never stops the loop."""

    def __init__(self, timeout=45):
        self.timeout = timeout

    def run(self, *args, timeout=None):
        try:
            return teams_signin.run(*args, timeout=timeout or self.timeout)
        except teams_signin.SignInError as exc:
            # A CLI error can echo message text: keep only the kind of failure.
            logger.warning("teams %s 没有成功（%s）", " ".join(args[:2]), type(exc).__name__)
            return None

    def messages_since(self, chat, since):
        rows = self.run("message", "list", "--chat-id=" + chat,
                        "--since=" + since.strftime("%Y-%m-%dT%H:%M:%SZ"), "--limit=30")
        return sorted((m for m in (rows if isinstance(rows, list) else [])
                       if isinstance(m, dict) and str(m.get("id", "")).isdigit()), key=lambda m: int(m["id"]))

    def send(self, chat, text):
        data = self.run("message", "send", "--chat-id=" + chat, "--content=" + text, "--content-type=markdown")
        data = data if isinstance(data, dict) else {}
        return str(data.get("OriginalArrivalTime") or data.get("id") or data.get("messageId") or "")


class Channel:
    """Watches the listed chats for one signed-in account and answers each question in its chat."""

    def __init__(self, teams=None, chat=None, state_dir=None):
        self.teams = teams or Teams()
        self.chat = chat or teams_chat.TeamsChat()
        # One event loop for the life of the process: TeamsChat's history and semaphore belong to it.
        self.loop = asyncio.new_event_loop()
        self.state_dir = Path(state_dir or settings.TEAMS_OWNER_STATE)
        self.name = settings.TEAMS_OWNER_NAME
        # Every answer is signed in words only, like something the account itself would write.
        self.sign = self.name + "："
        # "Hi EnGenie …" / "@EnGenie …"; a Chinese question may follow the name without a space.
        self.trigger = re.compile(
            rf"^\s*(?:hi|hey|@)?[\s,，]*{re.escape(self.name)}(?![A-Za-z0-9_])[\s,，:：!！.。-]*", re.I)
        self.owner = {}

    def _read_state(self):
        try:
            with open(self.state_dir / "state.json", encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = None
        state = state if isinstance(state, dict) else {}
        state["seen"] = state["seen"] if isinstance(state.get("seen"), dict) else {}
        return state

    def chats(self):
        return watched_chats(self.state_dir)

    def poll_once(self):
        """Reads what is new in every watched chat and handles it in order. → messages answered."""
        self.owner = teams_signin.identity()   # NotSignedIn until the owner signs in on the site page
        state = self._read_state()
        answered = 0
        for chat in self.chats():
            seen = state["seen"].get(chat)
            if not (isinstance(seen, str) and seen.isdigit()):
                state["seen"][chat] = str(int(time.time() * 1000))   # first start: from now on, never the history
                _write_json(self.state_dir / "state.json", state)
                continue
            since = datetime.fromtimestamp(int(seen) / 1000, timezone.utc) - timedelta(seconds=1)
            for message in self.teams.messages_since(chat, since):
                if int(message["id"]) <= int(seen):
                    continue
                state["seen"][chat] = str(message["id"])
                _write_json(self.state_dir / "state.json", state)
                try:
                    answered += bool(self.handle(chat, message))
                except Exception as exc:   # never stop the loop; message text stays out of the log
                    logger.warning("Teams 提问处理失败（%s）", type(exc).__name__)
            close_old_connections()
        return answered

    def address(self, chat, sender, owner):
        from accounts.models import PersonalTeamsConnection

        # The personal worker answers this sender in this chat. Keep the shared
        # channel available to all other paired senders and in other chats.
        watched = PersonalTeamsConnection.objects.filter(
            object_id=sender, linked_at__isnull=False, user__is_active=True,
        ).values_list("chats", flat=True).first()
        if chat not in (watched or ()):
            return OWNER_CHANNEL, owner

    def handle(self, chat, message):
        """One Teams message: ignore it, or answer it in the same chat. → the reply, or None."""
        text = str(message.get("content") or "").strip()
        if not text or (message.get("fromMe") and text.lstrip().startswith(self.sign)):
            return None   # never answer our own posts
        # The trigger is needed in a private chat too: that chat is the owner's own conversation with a person.
        hit = self.trigger.match(text)
        if not hit:
            return None
        text, mid = text[hit.end():].strip(), str(message["id"])
        sender = teams_chat._uuid(str(message.get("senderId") or "").rsplit(":", 1)[-1])
        owner = teams_chat._uuid(self.owner.get("object_id"))
        if not sender or not owner:
            return None
        address = self.address(chat, sender, owner)
        if not address:
            return None
        tenant, recipient = address
        # Private only when nobody but the asker and the signed-in account is in the chat: their one-to-one, or the
        # account's own chat with itself. Anything else answers as a group: other people can read it.
        pair = DIRECT.fullmatch(chat.lower())
        members = {part.lower() for part in pair.groups()} if pair else set()
        direct = bool(members) and members <= {sender, owner} and (sender != owner or members == {owner})
        activity = {
            "id": mid, "type": "message", "channelId": "msteams",
            "conversation": {"id": chat, "conversationType": "personal" if direct else "groupchat",
                             "isGroup": not direct, "tenantId": str(tenant)},
            "from": {"id": str(message.get("senderId") or ""), "aadObjectId": sender},
            "recipient": {"id": recipient},
            "channelData": {"tenant": {"id": str(tenant)}},
            "text": text,
        }
        if not direct:
            # The group rule in teams_chat wants a real mention of who was addressed: here that is the trigger itself.
            tag = f"<at>{self.name}</at>"
            activity["text"] = tag + " " + text
            activity["entities"] = [{"type": "mention", "text": tag, "mentioned": {"id": recipient, "name": self.name}}]
        reply = self.loop.run_until_complete(self.chat(activity, bot=address))
        if not reply:
            return None
        if tenant == OWNER_CHANNEL and reply == teams_chat.LINK and sender == owner:
            reply += "\n\n" + SELF_HINT   # the account itself is not linked: the pairing command is not for it
        elif tenant == OWNER_CHANNEL and teams_chat.LINK in reply:   # carries the pairing command: say how it is written here
            reply += "\n\n" + HINT.format(name=self.name)
        return reply if self.post(chat, reply) else None

    def post(self, chat, text):
        return self.teams.send(chat, self.sign + text)

    def run_forever(self):
        logger.info("Teams 共用账号通道：监听 %d 个聊天，触发词「Hi %s」。", len(self.chats()), self.name)
        waiting = False
        while True:
            try:
                self.poll_once()
                waiting = False
            except teams_signin.NotSignedIn:
                if not waiting:
                    logger.warning("Teams 共用账号通道：等待在「%s」页登录。", teams_signin.PAGE)
                    waiting = True
            except Exception as exc:
                logger.warning("Teams 共用账号通道：本轮检查失败（%s）", type(exc).__name__)
            finally:
                close_old_connections()
            time.sleep(settings.TEAMS_OWNER_POLL)

    def doctor(self):
        """[(ok, line)] for the wiring a deploy needs, without posting anything."""
        rows = [(bool(teams_signin.owner()), "登录账号：%s" % (teams_signin.owner() or "未设置（FOS_TEAMS_OWNER_EMAIL）"))]
        ready = teams_signin.installed()
        rows.append((ready, "teams 命令行：%s" % (teams_signin.version() or "未安装")))
        chats = self.chats()
        rows.append((bool(chats), "监听清单：%d 个聊天" % len(chats)))
        if not (teams_signin.owner() and ready):
            return rows
        try:
            rows.append((True, "已登录为 %s" % teams_signin.identity(fresh=True)["account"]))
        except teams_signin.SignInError as exc:
            rows.append((False, str(exc)))
            return rows
        for chat in chats:
            rows.append((bool(self.teams.run("message", "list", "--chat-id=" + chat, "--limit=1")), "能读取 %s" % chat[:48]))
        try:
            self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            probe = self.state_dir / ".probe"
            probe.write_text("x", encoding="utf-8")
            probe.unlink()
            rows.append((True, "进度目录可写：%s" % self.state_dir))
        except OSError as exc:
            rows.append((False, "进度目录 %s 不可写（%s）" % (self.state_dir, type(exc).__name__)))
        return rows
