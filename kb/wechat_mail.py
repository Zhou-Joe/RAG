"""Render a requested Outlook original from the published file, never from a model draft."""
import hashlib
import re
from datetime import datetime
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db.models import F
from django.utils import timezone

from .access import kb_accessible
from .active_fields import shows_all_fields
from .models import Document, SharePointFile
from .publication import digest
from .spreadsheet_rows import is_table_query_kb


UNCONFIRMED = "我无法核对这封邮件的完整原文。请提供邮件主题或上一条回复中的来源编号。"
_MAIL = re.compile(r"邮件|邮箱|电邮|自动答复|这封|那封|上[一]?封|第\s*[\d一二三四五六七八九十两]+\s*封|outlook|e-?mail", re.I)
_ORIGINAL = re.compile(
    r"原文|原始邮件|全文|正文|完整(?:的)?(?:内容|邮件)|(?:封|邮件)(?:的)?(?:详细|具体)?内容|"
    r"(?:original|verbatim|full|entire)\s+(?:e-?mail|message|text|body)|email body", re.I)
_CLAIM = re.compile(r"完整(?:的)?内容|(?:邮件原文|正文|收件人|原文|full email|email body)\s*[：:]", re.I)
_OTHER_TASK = re.compile(r"撰写|起草|写一封|拟一封|帮我写|翻译|总结|概括|摘要|不要.*(?:原文|全文)|draft|summari[sz]e|translate", re.I)
_REFERENCE = re.compile(r"\[(\d+)\]|(?:来源|引用)\s*(?:编号)?\s*(\d+)|第\s*([0-9一二三四五六七八九十]+)\s*封")
_ORDER = re.compile(r"^\s*(?:第\s*(\d{1,4})\s*封|[（(]?(\d{1,4})[.、。)）])\s*(.*)$")
_HEADER = re.compile(
    r"# (?P<subject>[^\n]+)\n\n(?:\*\*From:\*\* (?P<sender>[^\n]+)\n\n)?"
    r"\*\*Date:\*\* (?P<date>\S+)(?:\n{4}(?P<fence>\x60{3,})text\n(?P<body>.*)\n(?P=fence))?",
    re.DOTALL)


def _unescape(value):
    # Inverse of document_formats._source_literal, for the two headers only.
    return re.sub(r"\\([\\\x60*_{}\[\]()#!|~<>])", r"\1", value)


def _render(cfg, citation):
    try:
        pk = UUID(str(citation.get("doc_id")))
    except ValueError:
        return None
    item = SharePointFile.objects.select_related("current__kb__parent").filter(
        source__provider="outlook", current_id=pk, current__kb__parent_id=F("source__kb_id"),
        current__status=Document.Status.COMPLETED, current__file_type="txt",
    ).first()
    if not item:
        return None
    doc = item.current
    kb = doc.kb
    user = get_user_model().objects.filter(pk=cfg["user_id"], is_active=True).first()
    if (kb.slug not in cfg["allowed_kb_slugs"] or kb.slug != citation.get("kb_slug")
            or doc.original_name != citation.get("source") or digest(doc.md_content) != citation.get("document_digest")
            or not kb_accessible(user, kb) or not shows_all_fields(kb) or is_table_query_kb(kb)
            or citation.get("record_excerpt")):
        return None
    # The file version hashes the original UTF-8 bytes. Ingestion can normalize
    # line endings, so separately compare the indexed text with the decoded file.
    try:
        with doc.file.open("rb") as stream:
            raw = stream.read()
        if hashlib.sha256(raw).hexdigest() != item.current_version:
            return None
        text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except (OSError, UnicodeError, ValueError):
        return None
    if text != doc.md_content:
        return None
    message = None
    messages = list(doc.thread_messages.all())
    if messages:
        if len(messages) > 1:
            from .keyword_index import get_chunks
            ids = set(citation.get("selected_chunk_ids", []))
            chunks = get_chunks(kb.slug, doc.original_name, document_id=doc.pk)
            selected = {row["chunk_id"]: row["section"] for row in chunks if row["chunk_id"] in ids}
            if not ids or selected.keys() != ids or len(set(selected.values())) != 1:
                return None
            messages = [m for m in messages if m.section in selected.values()]
            if len(messages) != 1:
                return None
        message = messages[0]
        text = text[message.start:message.start + message.length]
    match = _HEADER.fullmatch(text)
    if not match:
        return None
    try:
        received = datetime.fromisoformat(match["date"])
        if received.tzinfo is None:
            return None
        if message and received != message.received:
            return None
        if not message and not doc.original_name.startswith(received.date().isoformat()):
            return None
        when = timezone.localtime(received).strftime("%Y-%m-%d %H:%M:%S") + f"（{timezone.get_current_timezone_name()}）"
    except (ValueError, OverflowError):
        return None
    lines = ["主题　" + _unescape(match["subject"])]
    if match["sender"]:
        lines.append("发件人　" + _unescape(match["sender"]))
    lines.append("收件时间　" + when)
    if "收件人" in cfg["question"]:
        lines.append("同步记录未提供收件人。")
    body = match["body"]
    if not body:
        lines.append("\n同步记录中的正文为空。")
    elif len(body) > 16_000:
        lines.append("\n邮件正文节选（仅前 16000 个字符，全文请在 EnGenie 中查看）\n" + body[:16_000])
    else:
        lines.append("\n邮件正文（同步原文）\n" + body)
    lines.append("\n[1] " + doc.original_name)
    return "\n".join(lines), [dict(citation, citation_number=1, outlook_version=item.current_version)]


def _source_number(reference, history):
    bracket, label, ordinal = reference
    value = bracket or label or ordinal
    if value.isdecimal() and len(value) <= 4:
        number = int(value)
    elif len(value) == 1 and value in "一二三四五六七八九十":
        number = "一二三四五六七八九十".index(value) + 1
    else:
        return None
    if not ordinal or not history:
        return number
    # The model can display a numbered list in a different order from its
    # source labels. Only follow an unambiguous label on that numbered line.
    lines = [_ORDER.match(line) for line in history[-1][1].splitlines()]
    numbered = [match for match in lines if match]
    if not numbered:
        return number
    rows = [m[3] for m in numbered if int(m[1] or m[2]) == number]
    if len(rows) != 1:
        return None
    markers = set(re.findall(r"\[(\d{1,4})\]", rows[0]))
    return int(markers.pop()) if len(markers) == 1 else None


def original_reply(cfg, result=None):
    """Resolve follow-ups against checked sources. Never use a filename in model text as authority."""
    question = cfg["question"].strip()
    if _OTHER_TASK.search(question):
        return None
    wants_original = _ORIGINAL.search(question)
    sources = cfg.get("previous_sources", [])
    history = cfg.get("published_history", [])
    if result is None:
        if not sources or not wants_original:
            return None
        refs = _REFERENCE.findall(question)
        if len(refs) == 1:
            number = _source_number(refs[0], history)
            if not number:
                return UNCONFIRMED, []
            sources = [c for c in sources if c.get("citation_number") == number]
        elif refs:
            return (UNCONFIRMED, []) if _MAIL.search(question) else None
        elif not re.search(r"这封|那封|上封|上一封|^(?:看下|查看|给我看)?(?:原文|全文|正文)[。！]?$", question):
            return None
        if len(sources) == 1:
            reply = _render(cfg, sources[0])
            if reply:
                return reply
        if _MAIL.search(question):
            return UNCONFIRMED, []
        return None
    draft, citations = result
    if not (wants_original or _CLAIM.search(draft)):
        return None
    if len(citations) == 1:
        verified = _render(cfg, citations[0])
        if verified:
            return verified
    if _MAIL.search(question) or _MAIL.search(draft) or (history and _MAIL.search(history[-1][1]) and not citations):
        return UNCONFIRMED, []
    return None
