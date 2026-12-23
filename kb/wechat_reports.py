"""Deliver the owner's inbox report through their verified ClawBot conversation."""
from datetime import timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from django.db import close_old_connections
from django.db.models import Exists, F, OuterRef, Q
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import desktop_reports, wechat_ilink as ilink
from .models import FeedReportDelivery
from .wechat_connection import active_connections, invalidate, unseal

WAITING = "wechat_waiting"
WINDOW = timedelta(hours=24)
SETUP = "请在个人设置中连接本人的微信，并给 ClawBot 发一条私信。"
DEFERRED = "报告已送达桌面。请在 7 天内私信 ClawBot，系统会自动补发微信通知。"
CANCELLED = "微信连接、投递计划或报告权限已变更，本次微信通知已取消。"


def connected(user_id):
    return bool(user_id and active_connections().filter(user_id=user_id).exists())


def require_connection(user_id):
    if not connected(user_id):
        raise ValueError(SETUP)


def remember_context(config, context, created_ms):
    """Only called for a verified, previously unseen DM. An old batch cannot renew the window."""
    now = timezone.now().timestamp()
    sent = min(now * 1000, int(created_ms)) / 1000 if created_ms else now
    if sent >= config.get("reply_at", 0):
        config.update(reply_at=sent, reply_context=context)


def preview(spec, headers, rows):
    """Store only a compact excerpt of the same output, including only matching rows for alerts."""
    from .report_messages import teams_card_summary
    summary = teams_card_summary(spec, headers, rows, max_bytes=1700)
    count, shown = summary["row_count"], summary["shown_rows"]
    lines = [f"共 {count} 条" if count == shown else f"共 {count} 条，展示前 {shown} 条"]
    lines.extend(f"{field['title']}：{field['value']}" for field in summary["facts"])
    return "\n".join(lines)


def _message(notice):
    from .feed_reports import _stored_destination, site_address
    delivery = notice.delivery
    zone = ZoneInfo(delivery.plan.timezone)
    when = timezone.localtime(delivery.scheduled_for or delivery.created_at, zone).strftime("%Y-%m-%d %H:%M %Z")
    kind = "条件已满足" if notice.conditional else "报告"
    if delivery.request_key.startswith("test:"):
        kind = "测试 · " + kind
    title = f"EnGenie · {kind}\n{notice.title}\n{when}"
    body = (delivery.digest.get("text") or delivery.digest.get("wechat_preview") or "").strip()
    footer = "完整报告已存入 EnGenie 桌面收件箱。"
    try:
        config = _stored_destination(delivery.plan)
        # Use the deployment or validated request origin, never a model-supplied
        # destination or a bearer download link in a private message.
        base = site_address(config if config.get("public_base_source") == "request" else {})["public_base"]
    except ValueError:
        base = ""
    if base:
        path = reverse("kb:desktop_report", args=[notice.pk])
        origin = urlsplit(base)
        if origin.path and path.startswith(origin.path.rstrip("/") + "/"):
            base = f"{origin.scheme}://{origin.netloc}"
        footer = "登录查看完整报告\n" + base + path
    # Leave room for the header and link, and send a single message per occurrence.
    room = max(0, 3400 - len((title + footer + "\n\n\n\n…").encode()))
    if len(body.encode()) > room:
        body = body.encode()[:room].decode(errors="ignore").rstrip() + "…"
    return "\n\n".join(filter(None, (title, body, footer)))


def expire():
    now = timezone.now()
    queue = FeedReportDelivery.objects.filter(status=WAITING)
    queue.filter(expires_at__lte=now).update(status="failed", error="微信补发期限已过，未发送微信通知。")
    binding = active_connections().filter(user_id=OuterRef("plan__created_by_id"), linked_at__lte=OuterRef("created_at"))
    queue.filter(~Exists(binding) | ~Q(plan_revision=F("plan__updated_at")) |
                 Q(scheduled_for__isnull=False, plan__enabled=False)).update(status="failed", error=CANCELLED)


@sensitive_variables()
def dispatch(delivery_id):
    """Claim just before network I/O. A transport failure of uncertain outcome is never replayed."""
    entry = FeedReportDelivery.objects.filter(pk=delivery_id)
    waiting = entry.filter(status=WAITING)
    row = waiting.select_related("plan__created_by").defer("content", "html_content", "digest").first()
    if row is None:
        return
    user = row.plan.created_by
    if (not user or not user.is_active or row.plan_revision != row.plan.updated_at
            or row.scheduled_for and not row.plan.enabled):
        waiting.update(status="failed", error=CANCELLED)
        return
    binding = active_connections().filter(user=user, linked_at__lte=row.created_at)
    link = binding.first()
    if not link or link.enabled_since and link.enabled_since > row.created_at:
        waiting.update(status="failed", error=CANCELLED)
        return
    try:
        config = unseal(link)
        if (config.get("peer") != link.peer_id or config.get("bot") != link.bot_id
                or not config.get("token") or not config.get("base")):
            raise ValueError
        context = config.get("reply_context")
        sent = config.get("reply_at", 0)
        if (not context or sent <= (timezone.now() - WINDOW).timestamp()
                or link.enabled_since and sent < link.enabled_since.timestamp()
                or row.processing_started_at and sent <= row.processing_started_at.timestamp()):
            return
        notice = desktop_reports.notices(user).filter(delivery_id=delivery_id).first()
        if not notice or not desktop_reports.visible(notice, user):
            waiting.update(status="failed", error=CANCELLED)
            return
        message = _message(notice)
    except Exception:
        waiting.update(status="failed", error="微信通知准备失败，请检查微信连接和报告权限。")
        return

    current = binding.filter(session_key=link.session_key, bot_id=link.bot_id, peer_id=link.peer_id,
                             enabled_since=link.enabled_since)
    if not current.exists():
        waiting.update(status="failed", error=CANCELLED)
        return
    if not waiting.filter(plan__created_by=user, plan__updated_at=row.plan_revision,
                          expires_at__gt=timezone.now()).update(status="sending", processing_started_at=timezone.now()):
        return
    try:
        ilink.send_text(config["token"], config["base"], link.peer_id, context, message,
                        f"engenie-report-{delivery_id.hex}")
    except ilink.ContextRejected:
        # Explicit rejection: only a newer message from this peer can retry it.
        status, error = WAITING, ""
    except ilink.SessionExpired:
        invalidate(current, reason="expired")
        status, error = "failed", "微信连接已失效，请重新扫码。"
    except Exception:
        status, error = "unknown", "微信发送结果未知，为避免重复通知，系统不会自动重发。"
    else:
        status, error = "accepted", ""
    entry.filter(status="sending").update(status=status, error=error)


def flush(user_id):
    """Called off the async polling loop after a new private conversation message."""
    try:
        pending = FeedReportDelivery.objects.filter(status=WAITING, plan__created_by_id=user_id,
                                                     expires_at__gt=timezone.now())
        for key in pending.order_by("created_at").values_list("pk", flat=True):
            dispatch(key)
    finally:
        close_old_connections()
