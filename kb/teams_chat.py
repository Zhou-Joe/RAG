"""Teams message policy and text-only bridge to the existing EnGenie chat agent.

Only trusted Teams socket and signed-in CLI adapters may supply activities. Never expose
this callback as a public HTTP endpoint.
"""
import asyncio
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass
from uuid import UUID

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q

from accounts import teams_link
from accounts.models import PersonalTeamsConnection
from . import access
from .config import llm_settings, retrieval_settings
from .history import field_visibility_scope
from .models import DEPARTMENT_GENERAL, KnowledgeBase
from .publication import visible_citations
from .streaming import bounded_events

logger = logging.getLogger(__name__)
LINK = "请在 EnGenie 的个人设置中打开「Teams 聊天」，生成绑定码后私聊我发送绑定命令。"
HELP = "私聊可直接提问，群聊请 @EnGenie。发送 /new 开始新对话。"
RETRY = "这次没有获得完整回答，请稍后重试或缩小问题范围。"
CHANGED = "账号、权限或来源已变化，请重新提问。"
MAX_CHARS = 6000
HISTORY_SECONDS = 1800
MAX_THREADS = 128
MAX_HISTORY_BYTES = 256 * 1024
MAX_EVENTS = 4096
# "[1]", "[1][2]", "[1, 2]", "[1-2]" left in an answer that is shown without sources.
CITED = re.compile(r"\s*\[\d+(?:\s*[,，\-–]\s*\d+)*\]")
# "Hi EnGenie …" in private chat: the greeting is dropped, so the pairing command the profile page shows
# works on the bot channel and on the owner channel (kb/teams_owner.py), which needs it.
GREETING = re.compile(r"^\s*(?:hi|hey)[\s,，]*@?engenie(?![A-Za-z0-9_])[\s,，:：!！.。-]*", re.I)


def _uuid(value):
    try:
        item = UUID(str(value))
        return str(item) if item.int else ""
    except ValueError:
        return ""


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class Question:
    identity: tuple
    conversation: str
    activity: str
    group: bool
    text: str

    channel = "teams"

    def scope(self):
        return _scope(self)

    def llm_options(self):
        return {"teams_chat": True,
                "teams_memory": "" if not self.group else ("asker" if _account_channel(self) else "others")}


def question(activity, bot=None):
    """One Teams message as a question. `bot` is the (tenant, app) that received it: the configured bot by default,
    or the signed-in account of the owner channel."""
    if not isinstance(activity, dict) or activity.get("type") != "message" or activity.get("channelId") != "msteams":
        return None
    if activity.get("value") or activity.get("deliveryMode") in ("notification", "expectReplies"):
        return None
    convo = activity.get("conversation")
    actor = activity.get("from")
    recipient = activity.get("recipient")
    channel = activity.get("channelData") or {}
    if not all(isinstance(item, dict) for item in (convo, actor, recipient, channel)):
        return None
    kind = str(convo.get("conversationType")).lower()
    if kind not in ("personal", "groupchat") or channel.get("channel") or channel.get("team"):
        return None
    group = kind == "groupchat"
    if convo.get("isGroup") is not None and convo["isGroup"] is not group:
        return None
    tenant, app = (_uuid(bot[0]), _uuid(bot[1])) if bot else (_uuid(settings.TEAMS_TENANT_ID), _uuid(settings.TEAMS_APP_ID))
    sender = _uuid(actor.get("aadObjectId"))
    channel_tenant = channel.get("tenant") or {}
    if not (tenant and app and sender and isinstance(channel_tenant, dict)):
        return None
    tenants = [t for t in (convo.get("tenantId"), channel_tenant.get("id")) if t is not None]
    if not tenants or any(_uuid(t) != tenant for t in tenants):
        return None
    bot = str(recipient.get("id", "")).lower()
    if bot not in (app, "28:" + app) or actor.get("role") == "bot" or str(actor.get("id")).lower() == bot:
        return None
    cid, mid = convo.get("id"), activity.get("id")
    if not all(isinstance(s, str) and s.strip() for s in (cid, mid)):
        return None
    text = activity.get("text", "")
    entities = activity.get("entities") or []
    if not isinstance(text, str) or not isinstance(entities, list):
        return None
    mentioned = False
    for entity in entities:
        if not isinstance(entity, dict) or entity.get("type") != "mention":
            continue
        target = entity.get("mentioned")
        if not isinstance(target, dict) or str(target.get("id", "")).lower() != bot:
            continue
        # Match the actual recipient identity. An @name typed as text is not a mention.
        tag = entity.get("text") or f"<at>{target.get('name', '')}</at>"
        if isinstance(tag, str) and re.fullmatch(r"<at(?:\s+[^>]*)?>[^<]+</at>", tag) and tag in text:
            text = text.replace(tag, " ")
            mentioned = True
    if group and not mentioned:
        return None
    return Question((tenant, app, sender), cid, mid, group, GREETING.sub("", text.strip(), count=1).strip())


def _account_channel(q):
    return q.identity[0] in (str(teams_link.OWNER_CHANNEL), str(teams_link.PERSONAL_CHANNEL))


def _scope(q):
    if q.identity[0] == str(teams_link.PERSONAL_CHANNEL):
        link = PersonalTeamsConnection.objects.select_related("user").filter(
            session_key=q.identity[1], object_id=q.identity[2], linked_at__isnull=False, user__is_active=True,
        ).first()
        if not link or q.conversation not in link.chats:
            return None
    else:
        link = teams_link.linked_identity(*q.identity)
    return access_scope(link, restrict_group=q.group and not _account_channel(q),
                        revision=getattr(link, "updated_at", None))


@dataclass(frozen=True)
class _MailboxScope:
    permissions: str
    children: frozenset


def _valid_scope(previous, current):
    if isinstance(previous, _MailboxScope) and isinstance(current, _MailboxScope):
        return previous.permissions == current.permissions and previous.children <= current.children
    return previous == current


def access_scope(link, *, restrict_group=False, revision=None, allow_new_mail=False):
    """Re-read the caller's libraries and visible fields on every turn and before publication.

    The link revision must only reflect binding or audience changes, never a polling heartbeat.
    """
    if not link or not access.can_use_kbs(link.user):
        return None
    user = link.user
    if restrict_group:
        # The bot channel in a group: only explicitly approved, generally shared roots and their shared children.
        shared = KnowledgeBase.objects.filter(access.kb_q(user), visibility="shared", department=DEPARTMENT_GENERAL)
        roots = shared.filter(parent=None, slug__in=settings.TEAMS_GROUP_KBS)
        permitted = shared.filter(Q(pk__in=roots) | Q(parent__in=roots))
        slugs = sorted(access.model_source_libraries(permitted).values_list("slug", flat=True))
        departments = [DEPARTMENT_GENERAL]
    else:
        # Whoever asks is answered as themselves, in a group of the owner channel as well as one-to-one: what
        # they may read and what they remember. The site lets such a group read along: only chats whose people
        # may see what anyone in them can read belong in the list.
        slugs = sorted(access.accessible_doc_slugs(user))
        departments = access.user_departments(user)
    allowed = set(slugs)
    fields = {s: v for s, v in field_visibility_scope(user).items() if s in allowed}
    if allow_new_mail and not restrict_group:
        # Outlook creates one child per synced file. A new message under an
        # already visible mailbox doesn't invalidate yesterday's conversation.
        # Keep old child identities so a deletion, move or revocation still does.
        children = frozenset(KnowledgeBase.objects.filter(
            parent__sharepoint_source__provider="outlook", parent__slug__in=allowed, slug__in=allowed,
        ).values_list("slug", "pk", "parent_id"))
        fixed = sorted(allowed - {slug for slug, _, _ in children})
        stamp = _MailboxScope(_key(user.pk, link.pk, link.linked_at, revision, fixed, departments, fields), children)
    else:
        stamp = _key(user.pk, link.pk, link.linked_at, revision, slugs, departments, fields)
    return user, stamp, slugs, departments


def _prepare(q, previous):
    close_old_connections()
    scope = q.scope()
    if not scope:
        return None
    user, stamp, slugs, departments = scope
    kept = []
    if previous and _valid_scope(previous[0], stamp) and time.monotonic() - previous[1] < HISTORY_SECONDS:
        cache = {}
        if all(visible_citations(turn[2], user, cache) for turn in previous[2]):
            kept = previous[2]
    cfg = {
        "llm": {**llm_settings(), **q.llm_options()},
        "top_k": retrieval_settings()["top_k"],
        "allowed_kb_slugs": slugs, "department": departments, "user_id": user.pk,
        "use_personal_memory": False, "question": q.text,
        "published_history": [message for ask, reply, _ in kept
                              for message in (("human", ask), ("ai", reply))],
    }
    if q.channel == "wechat":
        # Recheck the binding before saving a plan. The child needs neither
        # the peer ID nor the raw session key to identify this turn.
        cfg["wechat_binding"] = _key(q.identity[0])
        cfg["wechat_turn"] = _key(q.identity[0], q.activity)
    if q.channel == "wechat" and kept:
        # Preserve the last reply's validated document identity for requests
        # such as "show the original of [1]". Never send these references to the model.
        keys = ("doc_id", "document_digest", "kb_slug", "source", "citation_number", "record_excerpt",
                "selected_chunk_ids")
        cfg["previous_sources"] = [{key: item[key] for key in keys if key in item}
                                   for item in kept[-1][2] if item.get("doc_id")]
    # Personal memory on external channels: a turn is the text the channel took
    # from the verified sender. Whoever asks is answered from their own memory and may teach it there, in a group
    # of the owner channel as well as one-to-one. A reply others read is kept to the question asked, so that no
    # memory is volunteered. The bot channel brings nothing personal into a group.
    if not q.group or _account_channel(q):
        cfg.update(use_personal_memory=True, memory_external=True, memory_input=q.text)
    return stamp, cfg, kept


def _publishable(q, stamp, turns):
    scope = q.scope()
    if not scope or not _valid_scope(stamp, scope[1]):
        return False
    user, _, slugs, _ = scope
    cache = {}
    for _, _, citations in turns:
        if q.group and any(item.get("kb_slug") not in slugs for item in citations):
            return False
        if not visible_citations(citations, user, cache):
            return False
    return True


async def _answer(thread, cfg):
    from .agent import run_agent_stream
    from .citation_numbers import source_map
    pieces, citations, verified = [], [], None
    stream = run_agent_stream(cfg["question"], thread, "", cfg)
    async with aclosing(bounded_events(stream, timeout=settings.QA_TURN_TIMEOUT)) as events:
        async for event, data in events:
            if event == "error":
                return None
            if event == "verify":
                verified = data.get("ok") is True
            elif event == "citations":
                if data.get("replace"):
                    citations.clear()
                citations.extend(data.get("citations", []))
            elif event == "token" and not data.get("memory_receipt"):
                pieces.append(data.get("text", ""))
    answer = "".join(pieces).strip()
    if not answer or verified is False or (cfg["llm"].get("qa_enhance") and not verified):
        return None
    if cfg["llm"].get("wechat_chat") or settings.TEAMS_SHOW_SOURCES:
        labels = []
        for item in source_map(citations):
            name = item["kb_name"] if item["kind"] == "tracker" else item["source"]
            if name:
                labels.append(f"[{item['number']}] {name}")
        if labels:
            answer += "\n\n" + "\n".join(labels)
    else:
        # Shown without sources. The model still tied each claim to a read source and marked it: only the marks
        # go, so nothing in the chat points at a source the reader cannot open.
        answer = CITED.sub("", answer).strip()
        if not answer:
            return None
    if len(answer) > MAX_CHARS * 3:
        answer = answer[:MAX_CHARS * 3 - 40] + "\n（回答较长，已截短。请分段追问。）"
    return answer, citations


class TextChat:
    """Bounded, per-conversation memory for authenticated text adapters. Callers serialize each conversation."""
    def __init__(self):
        self.seen = OrderedDict()
        self.history = OrderedDict()
        self.limit = asyncio.Semaphore(settings.LLM_MAX_CONCURRENT_ANSWERS)

    async def _dispatch(self, q):
        thread = _key(q.identity, q.group, q.conversation)
        event = _key(thread, q.activity)
        if event in self.seen:
            return None
        self.seen[event] = None
        if len(self.seen) > MAX_EVENTS:
            self.seen.popitem(last=False)
        try:
            return await self._handle(q, thread)
        except Exception as exc:
            # Raw SDK and model errors can contain message contents or credentials.
            logger.warning("%s question failed (%s)", q.channel, type(exc).__name__)
            return RETRY
        finally:
            await sync_to_async(close_old_connections)()

    def _remember(self, thread, stamp, turns):
        # Tracker snapshots can dwarf the visible answer. Keep a contiguous
        # suffix with its complete source checks, never just its text.
        now = time.monotonic()
        remaining = MAX_HISTORY_BYTES
        saved = []
        for turn in reversed(turns[-6:]):
            remaining -= len(json.dumps(turn, ensure_ascii=False, default=str).encode())
            if remaining < 0:
                break
            saved.append(turn)
        self.history.pop(thread, None)
        if saved:
            self.history[thread] = stamp, now, saved[::-1]
        while self.history and (len(self.history) > MAX_THREADS or
                               now - next(iter(self.history.values()))[1] >= HISTORY_SECONDS):
            self.history.popitem(last=False)

    async def _generate(self, thread, cfg):
        return await _answer(thread, cfg)

    async def _ask(self, q, thread, *, unlinked=None, changed=None):
        if q.text.lower() == "/new":
            self.history.pop(thread, None)
            return "已清空你在本次聊天中的 EnGenie 上下文。"
        if len(q.text) > MAX_CHARS:
            return f"请将问题缩短到 {MAX_CHARS} 个字符以内。"
        async with self.limit:
            prepared = await sync_to_async(_prepare)(q, self.history.get(thread))
            if not prepared:
                self.history.pop(thread, None)
                return unlinked
            stamp, cfg, prior = prepared
            result = await self._generate(q.channel + "-" + _key(thread, stamp), cfg)
            if not result:
                return RETRY
            answer, citations = result
            turns = prior + [(q.text, answer, citations)]
            if not await sync_to_async(_publishable)(q, stamp, turns):
                self.history.pop(thread, None)
                return changed
            self._remember(thread, stamp, turns)
            return answer


class TeamsChat(TextChat):
    """One instance per socket worker. The adapter serializes each Teams chat."""

    async def __call__(self, activity, bot=None):
        q = question(activity, bot)
        if q is None:
            return None
        return await self._dispatch(q)

    async def _handle(self, q, thread):
        personal = q.identity[0] == str(teams_link.PERSONAL_CHANNEL)
        if personal and (not q.text or q.text.lower() == "/help" or re.match(r"^/?link(?:\s|$)", q.text, re.I)):
            name = settings.TEAMS_OWNER_NAME
            return f"发送「Hi {name} 你的问题」提问，发送「Hi {name} /new」开始新对话。回答会发到当前聊天。"
        if re.match(r"^/?link(?:\s|$)", q.text, re.I):
            if q.group:
                return "请勿在群里发送绑定码。请重新生成绑定码后私聊我完成绑定。"
            match = re.fullmatch(r"/?link\s+([0-9a-f]{20})", q.text, re.I)
            if not match:
                return LINK
            try:
                await sync_to_async(teams_link.consume)(match[1], *q.identity)
            except ValueError:
                return teams_link.INVALID
            self.history.pop(thread, None)
            return "已绑定 EnGenie。现在可以直接提问了。"
        if not q.text or q.text.lower() == "/help":
            return HELP + "\n" + LINK
        return await self._ask(q, thread, unlinked=CHANGED if personal else LINK, changed=CHANGED)
