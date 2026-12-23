"""Pull read-only Outlook mail through one owner-authorized Power Automate flow."""
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .outlook_messages import parse_message
from .sharepoint_client import (FolderClient, FolderError, INTERVALS, MAX_ITEMS, ResponseTooLarge, SlowDownload,
                                _json, flow_url)

MAX_RESPONSE = 100 * 1024 * 1024
TOP = 1000
# A flow may encode many attachments in one JSON response. Probe a small batch first.
ATTACHMENT_TOP = 25
TARGET_BYTES = 1024 * 1024
MAX_SIZE_DEPTH = 10
INCOMPLETE = "Outlook 单日邮件过多或响应不完整。请在工作流中选择更小的邮件文件夹，并核对 Top 和搜索查询。"
WRONG_RESPONSE = "请在工作流的响应中返回「获取电子邮件 (V3)」的完整正文。"


def _direct_ipv4(kb_id):
    """Resolve the designated Mac interface once per sync, including after DHCP changes."""
    if kb_id is None or str(kb_id) != os.environ.get("FOS_OUTLOOK_DIRECT_KB_ID", "").strip().lower():
        return None
    interface = os.environ.get("FOS_OUTLOOK_DIRECT_INTERFACE", "").strip()
    if not re.fullmatch(r"en[0-9]+", interface):
        raise FolderError("请配置 Outlook 直连使用的 macOS 网络接口，例如 en1。")
    try:
        address = IPv4Address(subprocess.check_output(
            ["/usr/sbin/ipconfig", "getifaddr", interface], text=True, stderr=subprocess.DEVNULL, timeout=3,
        ).strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        raise FolderError(f"Outlook 直连接口 {interface} 没有可用的 IPv4 地址，请检查网络。") from None
    if address.is_unspecified or address.is_loopback or address.is_link_local or address.is_multicast:
        raise FolderError(f"Outlook 直连接口 {interface} 的 IPv4 地址不可用。")
    return str(address)


def outlook_config(post, old, mode, layout, minutes, personal):
    if mode != "application" or not personal or layout != "single":
        raise FolderError("Outlook 同步需要个人 Entra 连接和一个工作流。")
    if minutes not in (5, *INTERVALS):
        raise FolderError("请选择有效的同步频率。")
    url = post.get("sp_list_url", "").strip() or old.get("list_url", "")
    if not url:
        raise FolderError("请填写 Outlook 工作流地址。")
    url = flow_url(url)
    if "sig" in parse_qs(urlsplit(url).query):
        raise FolderError("请使用仅允许指定 Entra 身份调用的工作流地址。")
    previous = old.get("outlook", {})
    previous_grouping = previous.get("grouping", "separate" if previous else "thread")
    grouping = post.get("ol_grouping", previous_grouping)
    if grouping not in ("thread", "message", "separate"):
        raise FolderError("请选择有效的 Outlook 分组方式。")
    if previous and grouping != previous_grouping:
        raise FolderError("已创建的 Outlook 知识库不能更改记录方式。")
    sender = post.get("ol_sender", previous.get("sender", "")).strip().casefold()
    subject = post.get("ol_subject", previous.get("subject", "")).strip()
    content = post.get("ol_mode", previous.get("mode", "both"))
    try:
        days = int(post.get("ol_days", previous.get("days", 7)))
    except (TypeError, ValueError):
        days = 0
    if not 1 <= days <= 3650:
        raise FolderError("历史邮件范围应为 1 到 3650 天。")
    if content not in ("body", "attachments", "both"):
        raise FolderError("请选择有效的邮件导入内容。")
    if sender:
        try:
            if len(sender) > 254 or any(c.isspace() for c in sender):
                raise ValidationError("invalid")
            validate_email(("mail" if sender.startswith("@") else "") + sender)
        except ValidationError:
            raise FolderError("请填写一个发件邮箱或以 @ 开头的域名。") from None
    if len(subject) > 200 or any(ord(c) < 32 for c in subject):
        raise FolderError("邮件主题关键词最多 200 个字符，不能换行。")
    options = {"mode": content, "sender": sender, "subject": subject, "days": days, "grouping": grouping}
    config = {"layout": "single", "list_url": url, "content_url": "", "outlook": options}
    if url == old.get("list_url") and options == {**previous, "grouping": previous_grouping} and old.get("outlook_since"):
        config["outlook_since"] = old["outlook_since"]
    return (dict(provider="outlook", auth_mode="application", folder="", interval_minutes=minutes,
                 mirror_deletes=False), config)


class OutlookClient(FolderClient):
    """Only the trigger URL is callable. Folder and mailbox stay fixed in the flow."""

    def __init__(self, config, mode, *, kb_id=None):
        if mode != "application" or not config.get("outlook"):
            raise FolderError("请重新保存 Outlook 同步设置。")
        super().__init__(config, mode, local_ipv4=_direct_ipv4(kb_id))
        self.options = config["outlook"]
        url = urlsplit(config["list_url"])
        self.scope = (url.hostname or "") + url.path
        self.messages = 0
        self._seen = set()

    def _page(self, first, last, *, checkpoint=None, low=0, high=None, terminal=False):
        query = (f"received:{first:%m/%d/%Y}" if first == last else
                 f"received>={first:%m/%d/%Y} AND received<={last:%m/%d/%Y}")
        if low:
            query += f" AND size>={low}"
        if high is not None:
            query += f" AND size<{high}"
        limit = MAX_RESPONSE
        if checkpoint is None:
            # A connection check must not transfer an entire Inbox of attachments.
            top, transfer = 1, {}
            if self.options["mode"] == "attachments":
                query += " AND hasattachment:true"
            query += " AND size<200000"
        else:
            # A working but slow link should renew the lease as data arrives.
            # Preserve the transport's independent 110s idle timeout.
            top = TOP if terminal or self.options["mode"] == "body" else ATTACHMENT_TOP
            # A single large message must ultimately fit. Raise the soft target as we narrow
            # the size range, without ever relaxing the hard cap or the read-idle deadline.
            if not terminal:
                limit = min(MAX_RESPONSE, max(TARGET_BYTES, 2 * low))
            seconds = max(900, limit // 8192) if first == last else 180
            transfer = {"checkpoint": checkpoint, "total_seconds": seconds}
        _, raw = self._call(self.config["list_url"], {
            "searchQuery": query, "top": top, "includeAttachments": self.options["mode"] != "body",
        }, limit, **transfer)
        page = _json(raw, WRONG_RESPONSE)
        if isinstance(page, list):
            return page, len(page) >= top
        if not isinstance(page, dict) or page.get("error") or not isinstance(page.get("value"), list):
            raise FolderError(WRONG_RESPONSE)
        rows = page["value"]
        return rows, len(rows) >= top or any(page.get(k) for k in (
            "@odata.nextLink", "nextLink", "nextCursor", "hasMore", "truncated"))

    def _windows(self, first, last, checkpoint, low=0, high=None, depth=0):
        """Split by day, then by disjoint half-open byte ranges, never by a returned URL."""
        checkpoint()
        terminal = depth >= MAX_SIZE_DEPTH or (high is not None and high - low <= 4096)
        try:
            rows, more = self._page(first, last, checkpoint=checkpoint, low=low, high=high, terminal=terminal)
        except (ResponseTooLarge, SlowDownload) as exc:
            if terminal:
                if isinstance(exc, SlowDownload):
                    raise
                raise FolderError(INCOMPLETE) from None
            rows, more = [], True
        if not more:
            yield rows
            return
        del rows
        if first != last:
            middle = first + timedelta(days=(last - first).days // 2)
            yield from self._windows(first, middle, checkpoint)
            yield from self._windows(middle + timedelta(days=1), last, checkpoint)
            return
        if terminal:
            raise FolderError(INCOMPLETE)
        # The final range has no upper bound, including when one message alone is too large.
        pivot = (low + high) // 2 if high is not None else max(64 * 1024, low * 4)
        yield from self._windows(first, last, checkpoint, low, pivot, depth + 1)
        yield from self._windows(first, last, checkpoint, pivot, high, depth + 1)

    def _files(self, rows, start, end):
        files = {}
        grouping = self.options.get("grouping", "separate")
        # Outlook generally returns newest first. Register the oldest matching subject first.
        for message in sorted(map(parse_message, rows), key=lambda m: m.received):
            if not start <= message.received <= end or not message.matches(
                    self.options["sender"], self.options["subject"]):
                continue
            key = message.key(self.scope)
            if key in self._seen:
                continue
            self._seen.add(key)
            self.messages += 1
            for file in message.files(self.scope, self.options["mode"], grouping):
                if len(files) >= MAX_ITEMS:
                    raise FolderError(INCOMPLETE)
                if file.key in files and file.version != files[file.key].version:
                    raise FolderError("同一邮件中的附件标识冲突，请检查 Outlook 工作流。")
                files[file.key] = file
        return files

    def batches(self, now, manual, checkpoint):
        """An overlap handles delayed search indexing. A manual sync also revisits the chosen history."""
        end = now.astimezone(timezone.utc)
        start = end - timedelta(days=self.options["days"])
        if stamp := self.config.get("outlook_since"):
            previous = datetime.fromisoformat(stamp) - timedelta(hours=1)
            start = min(previous, start) if manual else previous
        first = min(start.date(), end.date())
        while first <= end.date():
            last = min(first + timedelta(days=30), end.date())
            for rows in self._windows(first, last, checkpoint):
                yield self._files(rows, start, end)
                del rows
            first = last + timedelta(days=1)

    def preview(self, now):
        end = now.astimezone(timezone.utc)
        start = end - timedelta(days=self.options["days"])
        rows, limited = self._page(start.date(), end.date())
        files = self._files(rows, start, end)
        supported = [f for f in files.values() if f.supported]
        # Check a real attachment as well as a body when both are requested.
        for is_body in (True, False):
            sample = next((f for f in supported if isinstance(f.payload, bytes) == is_body), None)
            if sample:
                sample.content()
        return {"ok": True, "listed": len(supported), "messages": self.messages,
                "first": [f.name for f in supported[:6]], "limited": limited,
                "sample": supported[0].name if supported else "",
                "message": "Outlook 连接成功。仅抽查一封小于 200 KB 的邮件，正式同步不受此限制。"}

    @staticmethod
    def content(file):
        return file.content()
