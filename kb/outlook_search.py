"""List synced Outlook messages by the original received timestamp, one candidate per email."""
import json
import re
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.db.models import Q
from django.db.models.functions import Substr
from django.utils import timezone

from .keyword_index import get_chunks
from .models import Document, OutlookThreadMessage, SharePointFile
from .search_coverage import report_gap


_HEADER = re.compile(r"^# [^\n]+\n+(?:\*\*From:\*\* [^\n]+\n+)?\*\*Date:\*\* (\S+)")
_PAGE = 16  # kb_read_chunks accepts up to 16 candidate ids per call.


def _received_headers(source, slugs, day):
    start = timezone.make_aware(datetime.combine(day, time.min))
    end = start + timedelta(days=1)
    published = SharePointFile.objects.filter(
        source=source, current__kb__parent_id=source.kb_id, current__kb__slug__in=slugs,
        current__status=Document.Status.COMPLETED, current__file_type="txt",
    )
    return [item[:5] for item in received_messages(published, start, end)]


def received_messages(published, start, end):
    """Published, authorized Outlook bodies in [start, end), including old one-message TXT files."""
    last = (end - timedelta(microseconds=1)).astimezone(dt_timezone.utc).date()
    days = Q(current__original_name__lt=str(last + timedelta(days=1)))
    if start:
        days &= Q(current__original_name__gte=str(start.astimezone(dt_timezone.utc).date()))
    messages = OutlookThreadMessage.objects.filter(
        document_id__in=published.values("current_id"), received__lt=end,
    ).select_related("document__kb").only("received", "start", "length", "document__kb__slug", "document__original_name")
    messages = messages.filter(received__gte=start) if start else messages.order_by("-received")[:1]
    matches = [(m.received, str(m.document_id), m.document.kb.slug, m.document.original_name, m.section, m.start, m.length)
               for m in messages.iterator()]
    # Per-email files start with the UTC date. Verify the header, never a quoted date.
    docs = published.filter(days, current__thread_messages__isnull=True).annotate(
        header=Substr("current__md_content", 1, 8192)).values_list(
        "current_id", "current__kb__slug", "current__original_name", "header")
    for pk, slug, filename, header in docs.iterator():
        match = _HEADER.match(header)
        if not match:
            continue
        try:
            received = datetime.fromisoformat(match[1])
        except ValueError:
            continue
        if received.tzinfo is not None and (not start or start <= received) and received < end:
            matches.append((received, str(pk), slug, filename, "", 0, None))
    matches.sort(reverse=True)
    return matches if start else matches[:1]


def day_tool(mailboxes, allowed, child_slugs, selection):
    def outlook_day(kb_slug: str, received_on: str = "", offset: int = 0) -> str:
        """按收件日期列出 Outlook 库已同步的可读邮件正文。received_on 传 YYYY-MM-DD，留空为今天。
        每封邮件返回一个候选。用 kb_read_chunks 读取原文，再用 kb_select_evidence 选定。翻页传 next_offset。
        """
        box = mailboxes.filter(slug=kb_slug).first()
        if not box or not allowed(box):
            return "请从可读的 Outlook 邮箱目录中选择知识库。"
        if type(offset) is not int or offset < 0:
            return "offset 需要为非负整数。"
        try:
            day = date.fromisoformat(received_on) if received_on else timezone.localdate()
            if day.year in (1, 9999):
                raise ValueError
        except (ValueError, TypeError):
            return "收件日期请使用 YYYY-MM-DD。"
        source = box.sharepoint_source
        slugs = child_slugs(box)
        hits = _received_headers(source, slugs, day)
        rows = []
        for received, pk, slug, name, section in hits[offset:offset + _PAGE]:
            chunks = get_chunks(slug, name, document_id=pk)
            chunk = next((c for c in chunks if not section or c.get("section") == section), None)
            if not chunk:
                report_gap("邮件原文", slug)
                continue
            rows.append({**chunk, "kb_slug": slug, "source": name, "doc_id": pk,
                         "section": timezone.localtime(received).isoformat()})
        result = json.loads(selection.discover(rows, slugs, limit=_PAGE))
        last = source.runs.filter(status="done").order_by("-started_at").first()
        result.update(received_on=str(day), timezone=timezone.get_current_timezone_name(),
                      synced_messages=len(hits), last_sync_started=timezone.localtime(last.started_at).isoformat() if last else None,
                      next_offset=offset + _PAGE if offset + _PAGE < len(hits) else None,
                      limit_reached=offset + _PAGE < len(hits),
                      notice="仅统计已同步且可读的邮件正文，附件和引用的旧邮件不单独计数。按收件时间倒序，"
                             "section 为本地收件时间。按 next_offset 翻页并读取原文，回复时注明同步截止时间。")
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    return outlook_day
