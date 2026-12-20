"""Build a conversation TXT from the newest local revision and a partial Outlook poll."""
import hashlib
import re
from dataclasses import replace
from datetime import datetime

from django.db.models import Q

from .models import Document, OutlookThreadMessage
from .sharepoint_client import FolderError, _hash

_SEPARATOR = "\n\n---\n\n"
_LEGACY_NAME = re.compile(r"^\d{4}-\d\d-\d\d \d\d-\d\d-\d\d UTC ")
_HEADER = re.compile(r"^# [^\n]+\n\n(?:\*\*From:\*\* [^\n]+\n\n)?\*\*Date:\*\* (\S+)")
_UNREADABLE = "无法核对已有的 Outlook 会话正文，已保留原文件。"


def _read(doc, version, *, legacy=False):
    try:
        with doc.file.open("rb") as stream:
            raw = stream.read()
        if hashlib.sha256(raw).hexdigest() != version:
            # Attachments use a different version hash, even a TXT with a mail-like filename.
            if legacy:
                return None
            raise FolderError(_UNREADABLE)
        return _normalize(raw)
    except (OSError, UnicodeError):
        raise FolderError(_UNREADABLE) from None


def _normalize(raw):
    # Match the newline translation in the TXT reader. Offsets are Unicode characters.
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _legacy_parts(source, group, *, keys=None):
    """Only adopt verified Outlook-generated bodies. Manual uploads have no remote mapping."""
    documents = list(Document.objects.filter(
        tracker_item__tracker__kb_id=source.kb_id, tracker_item__outlook_key=group, file_type="txt"
    ).values_list("pk", flat=True))
    if not documents:
        return {}
    candidates = source.files.select_for_update(of=("self",)).filter(
        Q(current_id__in=documents) | Q(pending_id__in=documents),
        paused=False, excluded_name="",
    ).select_related("current", "pending").defer(
        "current__md_content", "current__html_content", "pending__md_content", "pending__html_content")
    if keys is not None:
        candidates = candidates.filter(remote_id__in=keys)
    parts = {}
    for pair in candidates:
        doc = pair.pending or pair.current
        if not _LEGACY_NAME.match(doc.original_name):
            continue
        text = _read(doc, pair.pending_version if pair.pending_id else pair.current_version, legacy=True)
        if text is None:
            continue
        match = _HEADER.match(text)
        if not match:
            raise FolderError(_UNREADABLE)
        try:
            received = datetime.fromisoformat(match[1])
        except ValueError:
            raise FolderError(_UNREADABLE) from None
        if received.tzinfo is None or not doc.original_name.startswith(f"{received:%Y-%m-%d %H-%M-%S} UTC "):
            raise FolderError(_UNREADABLE)
        parts[pair.remote_id] = (received, text, doc.pk)
    return parts


def _stored_parts(source, pair, doc):
    text = _read(doc, pair.pending_version if pair.pending_id else pair.current_version)
    parts = {}
    for part in doc.thread_messages.all():
        parts[part.key] = (part.received, text[part.start:part.start + part.length], part.legacy_id)
    if not parts or _SEPARATOR.join(body for _, body, _ in parts.values()) != text:
        raise FolderError(_UNREADABLE)
    # An owner may have paused or removed an original during an unsuccessful
    # consolidation. A later poll must not keep it in the replacement.
    originals = {key for key, (_, _, legacy) in parts.items() if legacy}
    if originals:
        active = source.files.filter(remote_id__in=originals, paused=False, excluded_name="")
        for key in originals.difference(active.values_list("remote_id", flat=True)):
            del parts[key]
    return parts


def thread_report(source, bodies):
    """Merge by scoped message ID, never by subject, text similarity or batch order."""
    first = bodies[0]
    key = _hash(first.group_key, "thread-body")
    pair = source.files.select_for_update(of=("self",)).filter(remote_id=key).first()
    if pair and (pair.paused or pair.excluded_name):
        return None, []
    revision = (pair.pending_id or pair.current_id) if pair else None
    doc = Document.objects.only("original_name", "file").get(pk=revision) if revision else None
    parts = _stored_parts(source, pair, doc) if doc else _legacy_parts(source, first.group_key)
    if doc:
        # An older per-email report could have been paused during consolidation.
        incoming = {body.key for body in bodies} - parts.keys()
        if incoming and source.files.filter(remote_id__in=incoming).exists():
            parts.update(_legacy_parts(source, first.group_key, keys=incoming))
    if not doc and len(bodies) == 1 and parts.keys() == {first.key}:
        # A manual history scan may revisit thousands of already indexed single emails.
        # Keep their original mapping until the conversation actually changes.
        if parts[first.key][1] == _normalize(first.content()):
            return first, []
    for body in bodies:
        legacy = parts[body.key][2] if body.key in parts else None
        parts[body.key] = (body.thread_received, _normalize(body.content()), legacy)

    messages, sections = [], []
    offset = 0
    for ident, (received, text, legacy) in sorted(parts.items(), key=lambda entry: (entry[1][0], entry[0])):
        messages.append(OutlookThreadMessage(key=ident, received=received, start=offset,
                                            length=len(text), legacy_id=legacy))
        sections.append(text)
        offset += len(text) + len(_SEPARATOR)
    first.check_size(offset - len(_SEPARATOR))
    raw = _SEPARATOR.encode().join(section.encode("utf-8") for section in sections)
    first.check_size(len(raw))
    name = doc.original_name if doc else first.name
    return replace(first, key=key, identifier=key, name=name, path=name, payload=raw, size=len(raw),
                   version=hashlib.sha256(raw).hexdigest()), messages


def originals_to_replace(item, doc):
    """Recheck the old links under lock before publishing a consolidation."""
    originals = dict(doc.thread_messages.exclude(legacy_id=None).values_list("key", "legacy_id"))
    if not originals:
        return []
    pairs = list(item.source.files.select_for_update(of=("self",)).filter(
        remote_id__in=originals, paused=False, excluded_name="").select_related("current__kb", "pending__kb"))
    if (len(pairs) != len(originals) or any(
            (p.pending_id or p.current_id) != originals[p.remote_id] or
            (p.pending_id and p.pending.status != Document.Status.FAILED) for p in pairs)):
        raise FolderError(_UNREADABLE)
    doc.thread_messages.update(legacy_id=None)
    return pairs
