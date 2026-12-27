"""Apply one chat delivery command against the creator's current report permissions."""
from __future__ import annotations

import re
import uuid
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils.crypto import salted_hmac

from . import access, feed_reports as reports, report_controls
from .active_fields import visible_fields
from .feed_cron import CronSchedule, cadence
from .models import FeedReportPlan, KbTracker, Message
from .report_sources import plan_source
from .tracker_subtables import available_details


CHANNELS = {"desktop": "桌面收件箱", "wechat": "本人微信", "email": "邮件", "teams": "Teams"}
CHANNEL_ALIASES = {"微信": "wechat", "wechat": "wechat", "桌面": "desktop", "桌面收件箱": "desktop",
                   "desktop": "desktop", "邮件": "email", "邮箱": "email", "email": "email", "teams": "teams"}
_CHANNEL = "|".join(sorted(CHANNEL_ALIASES, key=len, reverse=True))
_VIA = re.compile(
    rf"(?:(?:通过|改用|改成|换成|用|走|发送?到|推送到|发|投递到|\bvia |\buse |\bon |\bto )\s*(?:我的|本人)?"
    rf"({_CHANNEL})(?=$|吧|发|提醒|通知|推送|投递|私聊|频道|[\s，。,.！!])|"
    rf"^({_CHANNEL})(?=$|吧|[，。,.！!])|({_CHANNEL})\s*(?:发给我|提醒我|通知我|推给我))", re.I)
_NOT_VIA = re.compile(r"(?:不|不要|不用|别|不想|not|don't|do not)\s*$", re.I)
CHANGED = "任务或权限已变化，请重新查看我的投递任务。"
RULE_KEYS = {"columns", "filters", "range", "trigger", "documents", "group_by", "aggregates", "subtable"}


def actor(cfg, *, lock=False):
    user = get_user_model().objects.filter(pk=cfg["user_id"], is_active=True).first()
    if not user or not access.can_use_kbs(user):
        raise ValueError(CHANGED)
    if cfg["llm"].get("wechat_chat"):
        from .teams_chat import _key
        from .wechat_connection import active_connections
        links = active_connections().filter(user=user).exclude(bot_id="")
        if lock:
            links = links.select_for_update(of=("self",))
        session = links.values_list("session_key", flat=True).first()
        if not session or _key(session) != cfg.get("wechat_binding"):
            raise ValueError("微信绑定已失效，请重新连接。")
    else:
        message = Message.objects.filter(pk=cfg["user_message_id"], conversation_id=cfg["conversation_id"],
                                         role="user", conversation__user=user).select_related("conversation").first()
        if not message or not access.conversation_accessible(user, message.conversation):
            raise ValueError(CHANGED)
    return user


def libraries(user, cfg):
    scope = cfg.get("search_scope") or {}
    if scope.get("row"):
        raise ValueError("投递计划按知识库读取数据。请在知识库或普通聊天中设置，避免扩大当前记录范围。")
    qs = access.managed_kbs(user).filter(access.kb_q(user))
    if scope.get("kb"):
        return qs.filter(slug=scope["kb"])
    return qs.filter(parent=None, slug__in=cfg["allowed_kb_slugs"])


def plans(user, cfg):
    kbs = libraries(user, cfg)
    return (FeedReportPlan.objects.filter(created_by=user, writes_tracker=False, spec__kind="report")
            .filter(Q(tracker__kb__in=kbs) | Q(feed__kb__in=kbs, feed__created_by=user))
            .select_related("tracker__kb", "feed__kb", "created_by").order_by("-updated_at", "pk"))


def code(plan):
    return plan.pk.hex[:8]


def _references(items):
    result = {}
    for plan in items:
        key = code(plan)
        result[key] = (plan.pk, plan.updated_at) if key not in result else None
    return result


def references(cfg):
    return _references(plans(actor(cfg), cfg).select_related(None).only("pk", "updated_at"))


def catalog(cfg):
    user = actor(cfg)
    sources = []
    roots = libraries(user, cfg).select_related("tracker", "sharepoint_source").defer("sharepoint_source__connection")
    for kb in roots.order_by("name", "slug"):
        tracker = getattr(kb, "tracker", None)
        item = {"kb": kb.slug, "name": kb.name, "documents": kb.active_fields is None}
        if getattr(getattr(kb, "sharepoint_source", None), "provider", "") == "outlook":
            item["outlook"] = True
        if tracker and tracker.enabled:
            fields = visible_fields(kb, tracker)
            item["fields"] = fields
            item["subtables"] = {s["label"]: [c["label"] for c in s["fields"]]
                                 for s in available_details(tracker) if s["label"] in fields}
        sources.append(item)
    existing = list(plans(user, cfg))
    tasks = []
    for plan in existing:
        source = plan_source(plan)
        spec = reports.visible_report_spec(source, plan.spec)
        task = {"id": code(plan), "kb": source.kb.slug, "title": plan.spec.get("title"), "enabled": plan.enabled,
                "cron": plan.cron, "timezone": plan.timezone, "channel": plan.spec.get("delivery", {}).get("kind"),
                "digest": bool(spec.get("digest", {}).get("enabled")), "fields": reports.output_headers(spec)}
        if spec.get("trigger"):
            task["trigger"] = spec["trigger"]
        tasks.append(task)
    return {"sources": sources, "tasks": tasks}, _references(existing)


def schedule_text(plan):
    if plan.schedule_mode != "cron":
        return "采集后" if plan.schedule_mode == "after_collection" else "按需"
    cron = CronSchedule(plan.cron, plan.timezone)
    days, clock = cadence(cron)
    if clock:
        return days + " " + clock
    if cron.fields[1:] == ["*"] * 4:
        if cron.fields[0] == "0":
            return "每小时整点"
        if cron.fields[0].startswith("*/"):
            return "每 " + cron.fields[0][2:] + " 分钟"
    return "Cron " + plan.cron


def condition(rule):
    if "digest" in rule:
        return "Digest 判断「" + rule["digest"][:160] + "」"
    for key, join in (("all", " 且 "), ("any", " 或 ")):
        if key in rule:
            return "（" + join.join(condition(item) for item in rule[key]) + "）"
    ops = {"lt": "<", "gt": ">", "gte": "≥", "lte": "≤", "eq": "=", "ne": "≠",
           "contains": "包含", "is_missing": "为空", "is_present": "有值"}
    return f"{rule.get('field', '记录数')} {ops[rule['op']]} {rule.get('value', '')}".rstrip()


def describe(plan, *, detail=False):
    source = plan_source(plan)
    spec = reports.visible_report_spec(source, plan.spec)
    chosen = report_controls.selection(plan)
    channel = CHANNELS.get(chosen.get("kind"), "原渠道")
    if chosen.get("kind") == "teams":
        target = (reports._stored_destination(plan).get("teams_profile") or {}).get("target")
        channel += {"chat": " 私聊", "channel": " 频道"}.get(target, "")
    status = "已启用" if plan.enabled else "已暂停" if plan.schedule_mode != "manual" else "按需"
    line = f"#{code(plan)} 「{plan.spec['title']}」 · {source.kb.name} · {status} · {schedule_text(plan)} · {channel}"
    if spec.get("digest", {}).get("enabled"):
        line += " · Digest"
    trigger = spec.get("trigger")
    if trigger:
        line += " · " + ("全部满足 " if trigger.get("match") == "all" else "") + condition(trigger["condition"])
        line += "（首次满足时通知）" if trigger.get("notify") == "on_enter" else "（每次满足时通知）"
    if detail and spec:
        scope = spec.get("range", {})
        label = {"latest": "最新", "all": "全部", "today": "今天", "yesterday": "昨天", "this_week": "本周",
                 "last_week": "上周", "this_month": "本月", "last_month": "上月",
                 "days": f"最近 {scope.get('days')} 天", "dates": f"{scope.get('start')} 至 {scope.get('end')}"}
        basis = "数据范围"
        if "documents" in spec:
            basis = "邮件收件时间" if scope.get("field") == "_record_time" else "文档入库时间"
        line += "\n" + basis + " · " + label.get(scope.get("mode"), "原范围")
        line += " · " + "、".join(reports.output_headers(spec))
        if plan.next_run_at:
            when = plan.next_run_at.astimezone(ZoneInfo(plan.timezone))
            line += f"\n下次{'检查' if trigger else '投递'} {when:%Y-%m-%d %H:%M}（{plan.timezone}）"
    return line


def listing(cfg):
    lines = [describe(plan) for plan in plans(actor(cfg), cfg)]
    if not lines:
        return "当前范围内没有你创建的投递任务。"
    return "你的投递任务\n" + "\n".join(lines) + "\n可以按编号修改、暂停、恢复或删除。输入「回放投递 #编号」可试算最近 7 天。"


def replay(cfg, cmd, existing):
    from .report_replay import summarize

    reference = existing.get(cmd.get("id", "").lstrip("#").lower())
    if not reference:
        raise ValueError("请指定一个投递任务编号。")
    pk, updated = reference

    def reload_plan():
        current = plans(actor(cfg), cfg).filter(pk=pk, updated_at=updated).first()
        if not current:
            raise ValueError(CHANGED)
        return current

    plan = reload_plan()
    summary = summarize(plan, reload_plan)
    return "投递任务回放\n" + describe(plan, detail=True) + "\n" + summary


def deletion_warning(plan, cfg):
    # The previous *published* message must match both the session and the locked revision.
    session = cfg.get("wechat_binding") or cfg["conversation_id"]
    payload = f"{session}/{plan.created_by_id}/{plan.pk}/{plan.updated_at.isoformat()}"
    stamp = salted_hmac("kb.chat_delivery.delete", payload).hexdigest()[:12]
    return (f"即将删除投递任务 #{code(plan)}「{plan.spec['title']}」及其历史报告、通知和预览。"
            "知识库、原文档、追踪表和采集任务都会保留。\n请回复「确认删除」或「取消」。操作码 " + stamp)


def _channel(typed, requested, current):
    """Only use a named destination from the user's words, never a model guess."""
    for turn in reversed(typed.splitlines()):
        turn = turn.strip()
        channels, excluded = set(), set()
        for match in _VIA.finditer(turn):
            channel = CHANNEL_ALIASES[match[match.lastindex].lower()]
            (excluded if _NOT_VIA.search(turn[:match.start()]) else channels).add(channel)
        if channels:
            if len(channels) != 1 or channels & excluded or (requested and requested not in channels):
                raise ValueError("请明确选择一个投递渠道。")
            return channels.pop()
        if excluded:
            raise ValueError("请指定改用哪个投递渠道。")
    # Ambiguous mentions (e.g. Outlook email as data) need model disambiguation.
    # Email and Teams have additional recipient / workflow checks below.
    if requested != current and requested in ("wechat", "desktop") and not any(
            alias in typed.lower() for alias, channel in CHANNEL_ALIASES.items() if channel == requested):
        raise ValueError("请明确选择一个投递渠道。")
    return requested


def _destination(plan, requested, cfg, typed):
    chosen = report_controls.selection(plan)
    default = "wechat" if cfg["llm"].get("wechat_chat") else "desktop"
    requested = _channel(typed, requested, chosen.get("kind") if plan.spec else default)
    if not requested:
        if chosen:
            return chosen
        if plan.spec:
            return {"kind": reports.select_destination(reports.destination(plan))["kind"]}
        requested = default
    if requested not in CHANNELS:
        raise ValueError("请选择微信、桌面收件箱、邮件或 Teams。")
    result = {"kind": requested}
    if requested in ("teams", "email"):
        # Never take a URL, a profile owner, or an address from model output.
        from accounts.teams_workflows import Target, choices_for, task_reference
        saved = reports._stored_destination(plan)
        if requested == "email":
            addresses = re.findall(r"[\w.+%-]+@[\w.-]+\.[a-zA-Z]{2,}", typed)
            if not addresses and chosen.get("kind") == "email":
                return chosen
            if len(addresses) != 1:
                raise ValueError("请明确填写一个收件邮箱。")
            result["recipient"] = addresses[0]
            if chosen.get("kind") == "email":
                return result
            target = Target.EMAIL
        else:
            if not re.search(r"teams", typed, re.I):
                raise ValueError("请明确指定 Teams 工作流。")
            options = [c["target"] for c in choices_for(plan.created_by) if c["saved"]]
            if re.search(r"频道|channel", typed, re.I):
                target = Target.CHANNEL
            elif re.search(r"私聊|聊天|chat", typed, re.I):
                target = Target.CHAT
            elif len(options) == 1:
                target = options[0]
            else:
                raise ValueError("请指定个人设置中已保存的 Teams 聊天或频道工作流。")
        key = requested + "_profile"
        saved[key] = task_reference(plan.created_by, target, saved.get(key), kind=requested)
        plan.destination = reports._pack_destination(saved)
    return result


class MissingTrigger(ValueError):
    """The user requested a condition, but the proposed patch omitted it."""


def _same_destination(left, right, kind):
    if kind not in ("teams", "email"):
        return True
    key = kind + "_profile"
    try:
        current = reports._stored_destination(left).get(key)
        return bool(current) and current == reports._stored_destination(right).get(key)
    except ValueError:
        return False


def _save(plan, cmd, cfg, typed, *, new):
    source = plan_source(plan)
    patch = cmd.get("report", {})
    if not isinstance(patch, dict) or patch.keys() - (RULE_KEYS | {"title", "digest", "schedule"}):
        raise ValueError("请只设置报告字段、范围、条件、摘要和时间。")
    patch = dict(patch)
    remove_trigger = not new and re.search(
        r"(?:去掉|取消|移除|关闭|删除|不要)(?:投递|触发|发送)?条件|(?:remove|disable|cancel) (?:the )?(?:condition|trigger)",
        typed, re.I) and not re.search(
        r"(?:别|不要|不想|无需)(?:去掉|取消|移除|关闭|删除)|(?:don't|do not|never) (?:remove|disable|cancel)", typed, re.I)
    # A model may serialize omitted options as null. Never widen an alert to
    # an unconditional delivery without an explicit request to remove its trigger.
    if remove_trigger:
        patch["trigger"] = None
    elif "trigger" in patch and patch["trigger"] is None:
        patch.pop("trigger")
    if not new and not patch and not cmd.get("channel") and not _VIA.search(typed):
        raise ValueError("要调整这个任务的哪项设置？")
    # The chat format is strictly declarative. Existing calculated columns are
    # preserved on edits, but this path never installs model-written programs.
    if "columns" in patch:
        patch["columns"] = [{"label": c, "field": c} if isinstance(c, str) else c for c in patch["columns"]]
        if any(not isinstance(c, dict) or set(c) != {"label", "field"} for c in patch["columns"]):
            raise ValueError("请使用已有字段或文档提取字段。")
    spec = {**plan.spec, **patch}
    if "documents" in patch and (not isinstance(patch["documents"], dict) or "ids" in patch["documents"]):
        raise ValueError("文档投递请指定提取字段、要求和入库时间范围。")
    if "documents" in spec and (not plan.tracker_id or source.kb.active_fields is not None):
        raise ValueError("当前知识库仅允许从可见追踪字段创建投递。")
    if "documents" in spec and "range" in patch:
        mail = (new and getattr(getattr(source.kb, "sharepoint_source", None), "provider", "") == "outlook"
                and not re.search(r"附件|文档|文件|入库|attachment|document|file", typed, re.I))
        if mail or plan.spec.get("range", {}).get("field") == "_record_time":
            spec["range"] = {**patch["range"], "field": "_record_time"}
    if spec.get("trigger") is None:
        spec.pop("trigger", None)
    if "digest" in patch:
        digest = patch["digest"]
        if not isinstance(digest, dict):
            raise ValueError("请说明是否启用 Digest。")
        spec["digest"] = {"language": "zh-hans", **plan.spec.get("digest", {}), **digest}
    names_alert = re.search(r"条件(?:触发|投递)|condition(?:ed|al) delivery", typed, re.I)
    changes_threshold = re.search(
        r"(?:阈值|触发条件|threshold|trigger condition).{0,20}(?:改为|改成|设为|调整|to\b)|"
        r"(?:改为|改成|改到|设为|调整为|change.{0,20}to).{0,20}(?:高于|低于|大于|小于|超过|[<>≤≥]|above|below)", typed, re.I)
    requests_trigger = re.search(
            r"(?:一旦|如果|当.{1,80}时|低于|少于|小于|高于|大于|超过|不足|跌破|[<>≤≥]\s*=?\s*\d).{0,48}"
            r"(?:通知|提醒|推送|告诉我|说一声|发微信|预警|(?:就|才)(?:发|投递))|"
            r"(?:notify|alert|remind|let me know|ping me).{0,50}(?:whenever|\bwhen\b|\bif\b|below|above)|"
            r"\b(?:if|when|whenever)\b.{0,80}(?:notify|alert|remind|let me know|ping me|send)", typed, re.I)
    if not remove_trigger and not patch.get("trigger") and (
            requests_trigger or changes_threshold or names_alert and not plan.spec.get("trigger")):
        raise MissingTrigger("还没有可执行的触发条件。请说明达到什么条件才通知。")
    if "schedule" in patch:
        schedule = patch["schedule"]
        if not isinstance(schedule, dict) or not schedule.get("cron"):
            raise ValueError("请提供发送或检查时间。")
        spec["schedule"] = {"mode": "cron", "cron": schedule["cron"], "timezone": schedule.get("timezone") or plan.timezone}
    elif new:
        if not spec.get("trigger"):
            raise ValueError("希望几点发送，按天还是按周？")
        spec["schedule"] = {"mode": "cron", "cron": "0 * * * *", "timezone": plan.timezone}
    chosen = _destination(plan, cmd.get("channel"), cfg, typed)
    spec["delivery"] = chosen
    spec = reports.normalize(spec, source)
    if spec.get("trigger", {}).get("condition", {}).get("digest") and not spec["digest"].get("enabled"):
        raise ValueError("语义条件需要启用 Digest。")
    plan.document_based = "documents" in spec
    reports.require_feed(plan.created_by, source)
    access.require_feed_builder(plan.created_by, source)
    reports.validate_report_visibility(source, spec)
    if (cfg.get("report_site") and not cfg.get("wechat_turn") and chosen["kind"] in ("teams", "email")
            and access.can_edit_feed(plan.created_by, source)):
        saved = reports._stored_destination(plan)
        if not saved.get("public_base") or saved.get("public_base_source") == "request":
            saved.update(public_base=reports.public_base(cfg["report_site"]), public_base_source="request")
            plan.destination = reports._pack_destination(saved)
    report_controls.require_ready(plan, chosen, spec.get("digest", {}))
    if new:
        for other in FeedReportPlan.objects.filter(tracker=plan.tracker, created_by=plan.created_by, spec__kind="report"):
            if ({**other.spec, "title": ""} == {**spec, "title": ""}
                    and _same_destination(plan, other, chosen["kind"])):
                return "已有相同的投递任务，未重复创建。\n" + describe(other, detail=True)
    if any(plan.spec.get(k) != spec.get(k) for k in RULE_KEYS):
        plan.trigger_state = {}
    changed = [label for key, label in (
        ("title", "名称"), ("schedule", "时间"), ("range", "数据范围"), ("columns", "报告列"),
        ("filters", "筛选"), ("subtable", "子表"), ("group_by", "分组"), ("aggregates", "汇总"),
        ("documents", "文档提取"), ("trigger", "触发条件"), ("digest", "Digest"), ("delivery", "渠道")
    ) if plan.spec.get(key) != spec.get(key)]
    reports.save_report_plan(plan, plan.created_by, spec, enable=new or plan.enabled)
    receipt = "已创建并启用投递任务" if new else "已更新投递任务"
    if not new and changed:
        receipt += " · " + "、".join(changed)
    return receipt + "\n" + describe(plan, detail=True)


@transaction.atomic
def apply(cfg, cmd, existing, typed, *, confirm=""):
    user = actor(cfg, lock=True)
    action = cmd["action"]
    if action == "create":
        kb = libraries(user, cfg).select_for_update().filter(slug=cmd.get("kb")).first()
        if not kb:
            raise ValueError("请指定一个你有管理权限的知识库。")
        tracker, _ = KbTracker.objects.get_or_create(kb=kb)
        turn = cfg.get("wechat_turn") or str(cfg["user_message_id"])
        key = uuid.uuid5(uuid.NAMESPACE_URL, f"engenie/chat-delivery/{user.pk}/{turn}")
        plan = FeedReportPlan(pk=key, created_by=user, tracker=tracker, document_based=not tracker.enabled)
        previous = plans(user, cfg).filter(pk=key).first()
        if previous:
            return "已处理过这条指令。\n" + describe(previous)
        if FeedReportPlan.objects.filter(pk=key).exists():
            raise ValueError(CHANGED)
        return _save(plan, cmd, cfg, typed, new=True)
    reference = existing.get(cmd.get("id", "").lstrip("#").lower())
    if not reference:
        raise ValueError("请指定一个投递任务编号。")
    pk, updated = reference
    plan = plans(user, cfg).select_for_update(of=("self",)).filter(pk=pk, updated_at=updated).first()
    if not plan:
        raise ValueError(CHANGED)
    if action == "update":
        return _save(plan, cmd, cfg, typed, new=False)
    if action == "show":
        return "投递任务详情\n" + describe(plan, detail=True)
    if action == "delete":
        warning = deletion_warning(plan, cfg)
        if not confirm:
            return warning
        if confirm != warning:
            raise ValueError(CHANGED)
    if action not in {"pause", "resume", "delete"}:
        raise ValueError("请说明要如何调整投递任务。")
    result = report_controls.change(user, plan_source(plan), {"action": action, "plan_revision": updated.isoformat()})
    if action == "delete":
        return result["message"] + "知识库和原文档已保留。"
    plan.refresh_from_db()
    return result["message"] + "\n" + describe(plan, detail=True)
