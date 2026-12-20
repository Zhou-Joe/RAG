"""Convert Office 365 Outlook Get emails (V3) results into immutable sync files."""
import base64
import binascii
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import PurePosixPath

from .document_formats import _email_markdown, html_to_text
from .sharepoint_client import FolderError, RemoteFile, _hash, _usable

_INVALID = "Outlook 返回的邮件格式无效，请检查工作流的响应。"
_MISSING = "未收到附件内容，请在「获取电子邮件 (V3)」中开启「包括附件」。"


def _get(data, key, default=None):
    return data.get(key, data.get(key[0].upper() + key[1:], default))


def _text(value):
    if not isinstance(value, str) or re.search(r'[\ud800-\udfff]', value):
        raise FolderError(_INVALID)
    return value


def _flag(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.casefold() in ("true", "false"):
        return value.casefold() == "true"
    raise FolderError(_INVALID)


def _filename(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', "_", name).strip(" .")
    if not name:
        raise FolderError("Outlook 附件缺少有效文件名。")
    if len(name) > 255:
        suffix = PurePosixPath(name).suffix
        name = name[:255 - len(suffix)] + suffix if 0 < len(suffix) < 255 else name[-255:]
    return name


def _attachment_version(name, encoded):
    # Don't allocate another copy of an entire large workflow response just to
    # check whether this individual attachment has already been ingested.
    digest = hashlib.sha256()
    for offset in range(0, len(encoded), 65536):
        digest.update(encoded[offset:offset + 65536].encode("utf-8", errors="replace"))
    return _hash(name, digest.hexdigest())


@dataclass(frozen=True, repr=False)
class OutlookFile(RemoteFile):
    # Keep binary attachments encoded until the sync worker knows the version is new.
    payload: str | bytes | None = field(repr=False, compare=False)
    mime: str = field(repr=False, compare=False, default="")
    group_key: str = ""
    group_name: str = ""
    thread_received: datetime | None = None

    def content(self):
        if not self.supported:
            raise FolderError("不支持此 Outlook 附件格式。")
        if not self.payload:
            raise FolderError(_MISSING)
        self.check_size(self.size)
        if isinstance(self.payload, bytes):
            return self.payload
        if len(self.payload) > ((self.max_bytes + 2) // 3) * 4:
            self.check_size(self.max_bytes + 1)
        try:
            raw = base64.b64decode(self.payload, validate=True)
        except (ValueError, binascii.Error):
            raise FolderError("Outlook 附件的 Base64 编码无效。") from None
        self.check_size(len(raw))
        if not _usable(self, self.mime, raw):
            raise FolderError("Outlook 附件为空或内容与文件类型不符。")
        return raw


@dataclass(frozen=True, repr=False)
class Message:
    identifier: str
    received: datetime
    sender: str
    subject: str
    data: dict

    def key(self, scope):
        return _hash("outlook", scope, self.identifier)

    def matches(self, sender="", subject=""):
        sender = sender.strip().casefold()
        address = self.sender.casefold()
        if sender and not (address.endswith(sender) if sender.startswith("@") else address == sender):
            return False
        return subject.strip().casefold() in self.subject.casefold()

    def _group(self, scope, grouping):
        if grouping == "separate":
            return "", ""
        if grouping not in ("thread", "message"):
            raise FolderError("请选择有效的 Outlook 分组方式。")
        # IDs are opaque and case-sensitive. Missing or malformed thread metadata
        # isolates the message instead of linking unrelated mail by its subject.
        key = self.key(scope)
        conversation = _get(self.data, "conversationId")
        if (grouping == "thread" and isinstance(conversation, str) and 0 < len(conversation) <= 6000
                and conversation.isprintable() and " " not in conversation):
            key = _hash("outlook", scope, "conversation", conversation)
        name = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069<>]", "", self.subject)
        return key, name.strip()[:200].rstrip() or f"Outlook · {self.received:%Y-%m-%d}"

    def _body(self, key, title, group_key, group_name, threaded):
        body = _get(self.data, "body")
        if body is None:
            raise FolderError("未收到邮件正文，请返回完整的 Outlook 邮件记录。")
        html = _get(self.data, "isHtml")
        if isinstance(body, dict):
            html = _text(_get(body, "contentType", "")).casefold() == "html"
            body = _get(body, "content")
        body = _text(body)
        if html is None:
            html = bool(re.search(r"<(?:html|body|div|p|table|script|style|img)\b", body, re.I))
        # TXT sources also pass through the Markdown viewer. Reuse the offline email
        # formatter so literal Markdown in a message never embeds a remote image.
        headers = {"Subject": self.subject, "From": self.sender, "Date": self.received.isoformat()}
        try:
            if _flag(html):
                body = html_to_text(body)
            raw = _email_markdown(headers, body, []).encode("utf-8")
        except (ValueError, AssertionError):
            raise FolderError("邮件正文过长或格式无效，请检查原始邮件。") from None
        if group_key:
            title = f"{self.received:%Y-%m-%d %H-%M-%S} UTC {self.subject or 'Outlook'}"
        name = _filename(title + ".txt")
        return OutlookFile(key, key, name, name, hashlib.sha256(raw).hexdigest(), len(raw), None, raw,
                           group_key=group_key, group_name=group_name,
                           thread_received=self.received if threaded else None)

    def files(self, scope, mode, grouping="thread"):
        if mode not in ("body", "attachments", "both"):
            raise FolderError("请选择有效的 Outlook 导入内容。")
        message = self.key(scope)
        group_key, group_name = self._group(scope, grouping)
        title = _filename(f"{self.received:%Y-%m-%d} {self.subject or 'Outlook'}")
        if mode != "attachments":
            # Only a valid conversation ID can combine multiple bodies.
            yield self._body(_hash(message, "body"), title, group_key, group_name,
                             grouping == "thread" and group_key != message)
        if mode == "body":
            return
        attachments = _get(self.data, "attachments")
        if attachments is None:
            attachments = []
        if not isinstance(attachments, list):
            raise FolderError(_INVALID)
        if not attachments and _flag(_get(self.data, "hasAttachments", _get(self.data, "hasAttachment", False))):
            raise FolderError(_MISSING)
        occurrences = {}
        for item in attachments:
            if not isinstance(item, dict):
                raise FolderError(_INVALID)
            if _flag(_get(item, "isInline", False)):
                continue
            name = _filename(_text(_get(item, "name")))
            ident = _text(_get(item, "id") or "").strip()
            # Some flows omit attachment IDs. Keep same-name attachments distinct
            # without making their keys depend on the order of unrelated items.
            if ident:
                key = _hash(message, "id", ident)
            else:
                occurrences[name] = occurrences.get(name, 0) + 1
                key = _hash(message, "name", name, occurrences[name])
            encoded = _get(item, "contentBytes")
            if not isinstance(encoded, str):
                encoded = None
            # Outlook's nominal size includes overhead for some attachment types.
            # Use the byte count implied by the base64 instead and check again on decode.
            size = len(encoded) // 4 * 3 - encoded[-2:].count("=") if encoded and len(encoded) % 4 == 0 else None
            version = _attachment_version(name, encoded or "")
            mime = _text(_get(item, "contentType") or "").lower()
            yield OutlookFile(key, key, name, title + "/" + name, version, size, None, encoded, mime,
                              group_key=group_key, group_name=group_name)


def parse_message(data):
    """Validate routing fields first. Filter by range and sender before touching content."""
    if not isinstance(data, dict):
        raise FolderError(_INVALID)
    identifier = _text(_get(data, "internetMessageId") or _get(data, "id")).strip()
    if not identifier or len(identifier) > 6000:
        raise FolderError(_INVALID)
    timestamp = _text(_get(data, "receivedDateTime", _get(data, "dateTimeReceived")))
    try:
        received = datetime.fromisoformat(timestamp)
        if received.tzinfo is None:
            raise ValueError
        received = received.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise FolderError("Outlook 邮件缺少有效的收件时间或时区。") from None
    sender = _get(data, "from") or _get(data, "sender") or ""
    if isinstance(sender, dict):
        email = _get(sender, "emailAddress", sender)
        sender = _get(email, "address") if isinstance(email, dict) else None
    sender = _text(sender).strip()
    named = re.fullmatch(r"[^<>\r\n]*<([^<>]+)>", sender)
    if named:
        sender = named[1].strip()
    if sender and not re.fullmatch(r"[^<>,;\s@]+@[^<>,;\s@]+", sender):
        raise FolderError(_INVALID)
    subject = " ".join(_text(_get(data, "subject") or "").split())
    return Message(identifier, received, sender, subject, data)
