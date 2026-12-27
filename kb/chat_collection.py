"""Prepare a preview from the user's own messages in a regular web conversation."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlsplit

from django.contrib.auth import get_user_model
from django.db import transaction

from . import access, collector_api, mcp_profiles
from .connector_inputs import protect_inputs, source_urls
from .connector_tools import SENSITIVE
from .feed_protocol import validate_url
from .feed_reports import source_feed
from .models import ChatAutomation, ConnectorDraft, Message

_CHANGED = "当前对话或任务已变化，请从最新的任务消息继续。"
_KINDS = ("collect", "collect_deliver")
_SECRET_PARAMS = SENSITIVE | {"api_token", "client_secret", "key", "sig", "signature", "x_amz_signature"}
_SECRET_HEADER = re.compile(r"""(?:authorization|cookie|x-api-key)["']?\s*[:=：]\s*\S""", re.I)


def sensitive_url(url):
    parts = urlsplit(url)
    if parts.username is not None or (parts.hostname or "").endswith(
            (".environment.api.powerplatform.com", ".logic.azure.com", ".logic.azure.cn")):
        return True
    return any(k.lower().replace("-", "_") in _SECRET_PARAMS
               for query in (parts.query, parts.fragment) for k, v in parse_qsl(query) if v)


def contains_secrets(text):
    """Keep authentication inputs and workflow links in the protected task editor."""
    if _SECRET_HEADER.search(text):
        return True
    try:
        normalized = re.sub(r"https?://", lambda m: m[0].lower(), text, flags=re.I)
        if any(sensitive_url(url) for url in source_urls(normalized)):
            return True
        _, credentials = protect_inputs(text)
        return bool(credentials)
    except ValueError:
        return True


def mcp_names(user_id):
    """Only labels, never URLs, connection IDs, tool descriptions or credentials."""
    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    return list(mcp_profiles.connections_for(user).values_list("name", flat=True)) if user else []


def _actor(cfg, text):
    if (cfg.get("attachment_ids") or cfg.get("wechat_turn") or cfg["llm"].get("wechat_chat")
            or cfg["llm"].get("teams_chat") or (cfg.get("search_scope") or {}).get("row")):
        raise ValueError("请在普通聊天中直接说明自动采集要求。")
    turn = (Message.objects.select_related("conversation__user", "conversation__kb")
            .filter(pk=cfg["user_message_id"], role="user", conversation_id=cfg["conversation_id"],
                    conversation__user_id=cfg["user_id"], conversation__user__is_active=True).first())
    if not turn or turn.memory_command or turn.conversation.scope_kind == "record":
        raise ValueError(_CHANGED)
    user = turn.conversation.user
    if not access.conversation_accessible(user, turn.conversation):
        raise ValueError(_CHANGED)
    answer = turn.conversation.messages.filter(pk__gt=turn.pk).order_by("pk").first()
    if (not answer or answer.pk != cfg["answer_id"] or answer.role != "ai"
            or answer.completion_status not in ("queued", "running")):
        raise ValueError(_CHANGED)

    # Allow a continuation only across consecutive, unfinished collection prompts.
    # Never accept a rewritten URL, a tool reply or unrelated historical content.
    typed = turn.content.strip()
    if typed != text:
        earlier = (turn.conversation.messages.filter(pk__lt=turn.pk).select_related("chatautomation")
                   .order_by("-pk").iterator(chunk_size=8))
        while len(typed) < len(text):
            reply, request = next(earlier, None), next(earlier, None)
            card = getattr(reply, "chatautomation", None)
            if (not card or not card.inline or card.kind not in _KINDS or card.draft_id
                    or reply.role != "ai" or reply.completion_status != "complete"
                    or not request or request.role != "user" or request.memory_command):
                break
            typed = request.content.strip() + "\n" + typed
        if typed != text:
            raise ValueError(_CHANGED)
    return user


def _mentioned(name, text):
    return name and re.search(r"(?<![A-Za-z0-9_])" + re.escape(name) + r"(?![A-Za-z0-9_])", text, re.I)


def _destination(user, cfg, slug, text):
    if not slug:
        return None
    scope = cfg.get("search_scope") or {}
    libraries = access.managed_kbs(user).filter(access.kb_q(user), is_folder=True, parent=None)
    if scope.get("kb"):
        libraries = libraries.filter(slug=scope["kb"])
    else:
        libraries = libraries.filter(slug__in=cfg["allowed_kb_slugs"])
    kb = libraries.filter(slug=slug).first()
    if not kb:
        raise ValueError("找不到可管理的目标知识库，请检查库名或新建自动数据引擎。")
    if not _mentioned(kb.slug, text):
        if not _mentioned(kb.name, text) or libraries.filter(name=kb.name).exclude(pk=kb.pk).exists():
            raise ValueError("请明确指定要写入的知识库名称或标识。")
    return kb


def _connection(user, text, name):
    # An inferred name can narrow the search but never select an unmentioned connection.
    matches = [c for c in mcp_profiles.connections_for(user).only("name") if _mentioned(c.name, text)]
    if len(matches) != 1 or (name and matches[0].name.casefold() != name.casefold()):
        raise ValueError("请提供要采集的网页、API 地址，或个人设置中一个已授权的 MCP 连接名称。")
    return matches[0].pk


def _previous(user, cfg, previous_id):
    bound = (ChatAutomation.objects.select_for_update(of=("self",))
             .filter(answer__conversation_id=cfg["conversation_id"], answer__completion_status="complete",
                     answer__role="ai", answer_id__lt=cfg["user_message_id"], inline=True,
                     kind__in=_KINDS, draft_id__isnull=False)
             .order_by("-answer_id").values_list("draft_id", flat=True).first())
    if not bound or str(bound) != str(previous_id):
        raise ValueError(_CHANGED)
    job = (ConnectorDraft.objects.select_for_update(of=("self",)).select_related("user", "kb", "feed")
           .filter(pk=bound, user=user, created_via="chat", retain_context=True, tracker_plan_id=None,
                   revisions__isnull=True).first())
    if not job:
        raise ValueError(_CHANGED)
    if job.status == "running":
        raise ValueError("采集预览仍在生成，请稍后再补充要求，或先停止当前预览。")
    if job.mcp_connection_id:
        mcp_profiles.connection_for(user, job.mcp_connection_id)
    return job


@transaction.atomic
def prepare(cfg, *, text, previous_id=None, deliver=None, digest=None, kb_slug="", mcp_name="") -> ConnectorDraft:
    """Start one background preview on commit. Activation always uses the existing approval action."""
    text = text.strip()
    user = _actor(cfg, text)
    if contains_secrets(text):
        raise ValueError("请从聊天中的任务设置安全填写凭据，消息中只提供不含密钥的来源地址。")
    urls = list(dict.fromkeys(source_urls(text)))
    for url in urls:
        validate_url(url, allow_fragment=True)
    words = text
    for url in urls:
        words = words.replace(url, " ")
    language = "en" if cfg.get("memory_english") else "zh-hans"
    if not previous_id:
        kb = _destination(user, cfg, kb_slug, words)
        if urls and mcp_name:
            raise ValueError("请指定使用网页、API 或一个已授权的 MCP 连接。")
        connection = _connection(user, words, mcp_name) if not urls else None
        return collector_api.create_draft(
            user=user, requirement=text, api_url=urls[0] if urls else "", mcp_connection=connection,
            kb=kb, created_via="chat", conversation=True, response_language=language,
            collect_then_deliver=bool(deliver or digest))

    job = _previous(user, cfg, previous_id)
    if mcp_name and _connection(user, words, mcp_name) != job.mcp_connection_id:
        raise ValueError("更换 MCP 连接请新建采集任务。")
    if job.mcp_connection_id and urls:
        raise ValueError("MCP 任务只使用个人设置中的连接。")
    feed = source_feed(job, required=False)
    report_only = False
    if feed:
        access.require_feed_builder(user, feed)
        # For a report revision, give the agent only report tools. An explicit
        # change to collection starts a new collection preview on the same feed.
        report_only = deliver is True or (deliver is None and not urls and (
            job.report_only or job.spec.get("kind") == "report" or digest is not None))
        digest = (job.digest_requested if digest is None else digest) if report_only else False
        job.collect_then_deliver = False
    else:
        # The report tools require an enabled feed. Preserve the request on the
        # child preview until the user enables collection and has a data source.
        job.collect_then_deliver = bool((job.collect_then_deliver if deliver is None else deliver) or digest)
        digest = False
    child = collector_api.refine_draft(
        user=user, job=job, requirement=text, response_language=language, digest_requested=digest,
        api_url=urls[0] if urls and not report_only else collector_api.UNSET)
    if report_only:
        child.report_only = True
        child.save(update_fields=["report_only"])
    return child
