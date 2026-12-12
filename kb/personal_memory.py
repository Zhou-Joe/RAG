"""个人 agent.md 的条目、聊天写入与按账号召回。"""
from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from dataclasses import dataclass, replace
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import transaction

from .db_retry import retry_on_db_lock
from .keyword_index import query_terms
from .memory_address import ADDRESS_KEY, declines_storage, preferred_name, withdrawn_name
from .memory_aliases import (
    AliasChange, complete_change, conversation_topic, definition, discussed_name,
    discussion_only, parse_alias_change, same_name,
)
from .models import Conversation, Message, PersonalMemoryEntry as Entry


MAX_TEXT = 1500
PERSONAL_SOURCE = "本人保存的个人记忆 · "
_SAVE = re.compile(r"^(?:请你|请帮我|请|帮我|麻烦你)?(?:记住|记一下|记下来|记下|记到我的记忆里|记入个人记忆)"
                   r"[\s，,：:]*|^(?:please\s+)?(?:remember\b(?:\s+that\b)?|save (?:this|to (?:my )?memory)\b)[:\s,]*", re.I)
_FORGET = re.compile(r"^(?:请你|请帮我|请|帮我)?(?:忘记|忘掉|删除这条记忆|删除关于)(?:我说过的|这条记忆)?[\s，,：:]*|"
                     r"^(?:please\s+)?forget\b(?:\s+(?:that|about))?[\s,:]*", re.I)
_CORRECTION = re.compile(r"^(?:请)?(?:把|将)(?:我的记忆(?:里|中)的?|记忆(?:里|中)的?|这条记忆)?(.+?)(?:这条记忆|的记忆)?"
                         r"(?:改成|改为|更正为|更新为)(.+)$|^(?:change|update) (?:my )?memory (.+?) to (.+)$", re.I)
_FUTURE = re.compile(r"^(?:以后|今后|往后|从现在起|从现在开始|from now on\b)", re.I)
_STANDING = re.compile(r"^(?:我们(?:班组?|团队|部门|组)?|我)(?:里|内部)?(?:把|称|说的)|"
                       r"^(?:when I say\b|we call\b)", re.I)
_PREFERENCE = re.compile(r"(?:我(?:更?喜欢|更?希望|偏好|习惯)|回答时|回复时|优先|一律|先列|请用|"
                         r"默认用|用.{0,12}(?:回答|回复)|(?:回答|回复|汇报|摘要).{0,8}(?:用|先|要)|摘要先|"
                         r"prefer\b|(?:answer|reply|respond) (?:in|with|using)\b|when (?:answering|replying)|"
                         r"please (?:use|start)|always (?:use|start)|bullet points)", re.I)
_ACTION_TAIL = re.compile(r"(?:[。！？；;]\s*|\n+|(?<=[.?!])\s+|[，,]\s*(?=然后|再帮我|顺便|请帮我|帮我查|能再帮我|then\b|and then\b))"
                          r"(?=(?:然后|顺便|再帮我|请帮我|能再帮我|请查|帮我查|请问|现在请|what\b|which\b|how\b|then\b|and then\b)|[^。！？.!?\n]{1,180}[？?])", re.I)


class MemoryConflict(ValueError):
    """条目已被另一端修改，须重新读取。"""


@dataclass(frozen=True)
class Teaching:
    action: str
    text: str
    old: str = ""
    question: str = ""
    alias_change: AliasChange | None = None


def _normal(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" 。.！!，,：:‘’“”\"'「」")


def _alias(text: str) -> str:
    if binding := definition(text):
        return _normal(binding.short)
    value = _normal(text)
    # “把二号站简称为蓝二”与“蓝二现在指二号站”维护同一条别名。
    reverse = re.search(r"(?:把|将).+?(?:简称(?:为)?|称(?:作|为)|叫(?:作|做)?)\s*([^，。；,;]{1,64})$", value)
    if reverse:
        return _normal(reverse[1])
    value = re.sub(r"^(?:(?:以后|今后|从现在起|在我们班[，,]?|我们(?:班组?|团队|组)?(?:里)?|我)(?:说的|说|用)?\s*)+", "", value)
    direct = re.match(r"(.{1,64}?)(?:现在|以后)?(?:改指|是指|指的是|就是指|就是|指代|代表|"
                      r"指(?!出|南|标|令|导|定|明|示|挥|引|数|纹|针))\s*.+", value)
    english = re.match(r"(?:when i say\s+)?(.{1,64}?)(?:,?\s+i mean|\s+means|\s+refers to|\s+stands for)\s+.+", value)
    return _normal((direct or english)[1]) if direct or english else ""


def parse_teaching(message: str) -> Teaching | None:
    """仅解析用户主动教授的原话，分开同一条消息里后续的提问。"""
    statement, *tail = _ACTION_TAIL.split(message.strip(), maxsplit=1)
    text = statement.strip()
    question = tail[0].strip() if tail else ""
    if not text or "?" in text or "？" in text or re.search(r"(?:吗|么)[。！]?$", text) or declines_storage(message):
        return None
    save = _SAVE.match(text)
    address = preferred_name(text[save.end():] if save else text)
    if address is not None:
        return Teaching("address", address, question=question) if address else None
    if name := withdrawn_name(text):
        return Teaching("forget_address", name, question=question)
    if match := _FORGET.match(text):
        action, body, old = "forget", text[match.end():], ""
        if _normal(body) in {"我的称呼", "我的昵称", "我的首选称呼", "my nickname", "my preferred name"}:
            return Teaching("forget_address", "", question=question)
    elif (match := _CORRECTION.match(text)) and ("记忆" in text or match[3]):
        old, body = (match[1], match[2]) if match[1] else (match[3], match[4])
        action = "replace"
    elif save:
        action, body, old = "save", text[save.end():], ""
        if re.match(r"^(?:when (?!i say\b)|whether\b|what happened\b|how (?:we|i) met\b)", body, re.I):
            return None
        if change := parse_alias_change(body):
            return Teaching("save", body, question=question, alias_change=change)
    elif discussion_only(text):
        return None
    elif change := parse_alias_change(text):
        return Teaching("save", text, question=question, alias_change=change)
    elif ((_STANDING.match(text) and _alias(text))
          or (_FUTURE.match(text) and (_alias(text) or _PREFERENCE.search(text)))
          or (re.match(r"^更正[：:，,]", text) and _alias(text[3:]))):
        action, body, old = "save", re.sub(r"^更正[：:，,]\s*", "", text), ""
    else:
        return None
    return Teaching(action, body.strip(), old.strip(), question)


def resolve_teaching(conversation: Conversation, instruction: Teaching | None) -> Teaching | None:
    """Handle fully specified commands locally; the chat model phrases free-form teachings in context."""
    if instruction and instruction.action == "save" and not instruction.alias_change:
        return None
    if instruction and instruction.action in {"replace", "forget"}:
        item = _find_one(conversation.user_id, instruction.old or instruction.text)
        if not item or (instruction.action == "replace" and _normal(instruction.old) == _normal(item.text)):
            return None
    if not instruction or not instruction.alias_change:
        return instruction
    change = instruction.alias_change
    resolved = complete_change(change, None)
    previous = ""
    if not resolved:
        from django.db.models.functions import Substr
        recent = list(conversation.messages.order_by("-pk").annotate(snippet=Substr("content", 1, 1600))
                      .values_list("role", "completion_status", "snippet")[:2])
        previous = next((text for role, _, text in recent if role == Message.Role.USER), "")
        topic = conversation_topic(previous)
        if not topic and recent and recent[0][:2] == (Message.Role.AI, "complete"):
            topic = discussed_name(previous, recent[0][2], change)
        resolved = complete_change(change, topic)
    if not resolved and (change.short and change.full or change.naming_short and change.rejected):
        anchor = change.rejected if change.naming_short else change.short
        known = {b.full for row in Entry.objects.filter(user_id=conversation.user_id, kind=Entry.Kind.KNOWLEDGE)
                 if (b := definition(row.text)) and same_name(b.short, anchor)}
        if len(known) == 1:
            resolved = complete_change(change, AliasChange(short=anchor, full=known.pop()))
    if resolved:
        return replace(instruction, alias_change=resolved)
    if not change.needs_topic or re.search(r"简称|缩写|别名|分别指|指哪|指什么|abbreviation|short name|stand for", previous, re.I):
        return Teaching("clarify_alias", "", question=instruction.question)
    return None


def _key(text: str) -> str:
    if preferred_name(text):
        return ADDRESS_KEY
    alias = _alias(text)
    return hashlib.sha256((("alias:" + alias) if alias else ("text:" + _normal(text))).encode()).hexdigest()


def list_entries(user_id: int) -> list[Entry]:
    return list(Entry.objects.filter(user_id=user_id).defer("embedding"))


def _address_entries(entries: list[Entry]) -> list[Entry]:
    # 旧版把「记住，以后叫我…」按整段文字建键。首次改称呼时沿用原条目。
    addresses = [item for item in entries if item.key == ADDRESS_KEY or preferred_name(item.text)]
    return sorted(addresses, key=lambda item: item.key != ADDRESS_KEY)


def document_version(entries: list[Entry]) -> str:
    return hashlib.sha256("".join(sorted(str(item.revision) for item in entries)).encode()).hexdigest()


def markdown(entries: list[Entry]) -> str:
    sections = ["# agent.md"]
    for kind, title in Entry.Kind.choices:
        lines = ["- " + item.text.replace("\n", "\n  ") for item in entries if item.kind == kind]
        sections.append("## " + title + ("\n\n" + "\n".join(lines) if lines else ""))
    return "\n\n".join(sections) + "\n"


def _clean(text: str) -> str:
    text = text.replace("\r\n", "\n").strip()
    if not _normal(text) or len(text) > MAX_TEXT or "\x00" in text:
        raise ValueError("每条记忆请填写 1 至 1500 个字符。")
    return text


def _save(user_id: int, text: str, kind: str, *, item: Entry | None = None, source: Message | None = None,
          collapse_addresses: bool = True) -> Entry:
    text = _clean(text)
    if kind not in Entry.Kind.values:
        raise ValueError("请选择有效的记忆类别。")
    key = _key(text)
    addresses = []
    if collapse_addresses and key == ADDRESS_KEY:
        addresses = _address_entries(list_entries(user_id))
        existing = addresses[0] if addresses else None
    else:
        existing = Entry.objects.filter(user_id=user_id, key=key).first()
    if item and existing and existing.pk != item.pk:
        raise MemoryConflict("已有一条相同的记忆。")
    if existing and item is None and source is None and (existing.text, existing.kind) != (text, kind):
        raise MemoryConflict("已有一条相同的记忆。")
    if collapse_addresses and key == ADDRESS_KEY and existing and source and preferred_name(existing.text) == preferred_name(text):
        text = existing.text
    item = item or existing
    if item is None:
        return Entry.objects.create(user_id=user_id, key=key, kind=kind, text=text, source_message=source)
    if (item.text, item.kind, item.key) != (text, kind, key):
        item.key, item.kind, item.text, item.revision, item.source_message = key, kind, text, uuid.uuid4(), source
        item.embedding, item.embedding_stamp = None, ""
        item.save(update_fields=["key", "kind", "text", "revision", "source_message", "updated_at",
                                 "embedding", "embedding_stamp"])
    if len(addresses) > 1:
        Entry.objects.filter(user_id=user_id, pk__in=[row.pk for row in addresses[1:]]).delete()
    return item


def _delete(item: Entry) -> None:
    if item.key == ADDRESS_KEY or preferred_name(item.text):
        addresses = _address_entries(list_entries(item.user_id))
        if addresses and addresses[0].pk == item.pk:
            Entry.objects.filter(user_id=item.user_id, pk__in=[row.pk for row in addresses]).delete()
            return
    item.delete()


def _lock_owner(user_id: int) -> None:
    get_user_model().objects.select_for_update().only("pk").get(pk=user_id)


def entry_snapshot(item: Entry) -> dict:
    return {"kind": "personal_memory", "entry_id": str(item.pk), "revision": str(item.revision),
            "source": PERSONAL_SOURCE + item.get_kind_display(), "text": item.text}


def teaching_source(user_id, conversation_id, message_id, user_text, quote="", *, external=False):
    """Bind chat writes to the signed-in user's actual turn, independently of the note's wording.
    external=True: a channel that keeps no copy of its messages (Teams). Its turn is the text the channel itself
    took from the verified sender, so there is no stored message to bind to and no stored message to point at."""
    if external:
        if not user_text:
            raise ValueError("This user message is unavailable.")
        source = SimpleNamespace(pk=None, content=user_text)
    else:
        source = Message.objects.filter(pk=message_id, role=Message.Role.USER, conversation_id=conversation_id,
                                        conversation__user_id=user_id, conversation__user__is_active=True).first()
        if not source or not user_text or user_text not in source.content:
            raise ValueError("This user message is unavailable.")
    if declines_storage(source.content):
        raise ValueError("The user asked not to save this message.")
    if quote and _clean(quote) not in user_text:
        raise ValueError("For a reworded fact, use statement with a complete sentence.")
    return source


def previous_teaching(user_id, conversation_id, message_id):
    """Only expose still-current entries taught in the immediately preceding user turn."""
    previous = Message.objects.filter(conversation_id=conversation_id, conversation__user_id=user_id,
                                      role=Message.Role.USER, pk__lt=message_id).order_by("-pk").values("pk")[:1]
    return [entry_snapshot(row) for row in Entry.objects.filter(user_id=user_id, source_message_id__in=previous)
            .defer("embedding").order_by("pk")]


def memory_page(user_id, cursor="", size=20):
    rows = Entry.objects.filter(user_id=user_id).defer("embedding").order_by("pk")
    if cursor:
        try:
            rows = rows.filter(pk__gt=uuid.UUID(cursor))
        except ValueError:
            raise ValueError("Use the next_cursor from the previous page.") from None
    page = list(rows[:size + 1])
    return [entry_snapshot(item) for item in page[:size]], str(page[size - 1].pk) if len(page) > size else ""


def memory_source_text(user_id, snapshot):
    """Show the teaching turn for this revision only, never an attachment or another user's chat."""
    return (Entry.objects.filter(user_id=user_id, pk=snapshot["entry_id"], revision=snapshot["revision"],
                                 source_message__role=Message.Role.USER, source_message__conversation__user_id=user_id)
            .values_list("source_message__content", flat=True).first() or "")[:MAX_TEXT]


def _complete_note(text):
    text = _clean(text)
    if re.match(r"^(?:不对[，,。！\s]|不是这样[，,。！\s]|no[,，]\s|nope[,，]\s)", text, re.I):
        raise ValueError("Write a standalone statement that identifies the subject and corrected fact.")
    return text


class MemoryLookupChanged(MemoryConflict):
    """Another writer changed the set of candidates after lookup."""


def catalog_revisions(user_id):
    return set(Entry.objects.filter(user_id=user_id).values_list("revision", flat=True))


@retry_on_db_lock(base_delay=0.04, message="个人记忆正在更新，请稍后重试。")
@transaction.atomic
def save_taught_excerpt(user_id, conversation_id, message_id, user_text, quote, kind, target=None, old_fragment="",
                       *, statement="", lookup_revisions=None, external=False):
    """Commit a standalone teaching or a legacy excerpt against the reviewed version."""
    source = teaching_source(user_id, conversation_id, message_id, user_text, quote if not statement else "",
                             external=external)
    if kind is not None and kind not in Entry.Kind.values:
        raise ValueError("Choose knowledge or preference.")
    _lock_owner(user_id)
    if lookup_revisions is not None and not target and catalog_revisions(user_id) != lookup_revisions:
        raise MemoryLookupChanged("Memory changed during lookup. Search again before saving.")
    text = statement or quote
    if old_fragment and not statement:
        if not target or target["text"].count(old_fragment) != 1:
            raise ValueError("Choose one exact fragment of the referenced memory to replace.")
        text = target["text"].replace(old_fragment, quote, 1)
    text = _complete_note(text)
    item = None
    if target:
        item = Entry.objects.filter(user_id=user_id, pk=target["entry_id"]).first()
        if not item or (str(item.revision) != target["revision"] and
                        not (item.source_message_id == source.pk and item.text == text)):
            raise MemoryConflict("This memory changed in another session. Leave the newer version in place.")
        kind = kind or item.kind
    else:
        existing = Entry.objects.filter(user_id=user_id, key=_key(text)).first()
        if existing and _normal(existing.text) != _normal(text):
            raise MemoryConflict("Use the matching memory's ref to correct it.")
        if existing:
            item, text, kind = existing, existing.text, existing.kind
    saved = _save(user_id, text, Entry.Kind.PREFERENCE if preferred_name(text) else (kind or Entry.Kind.KNOWLEDGE),
                  item=item, source=source if source.pk else None)   # a turn that is not stored cannot be pointed at
    return entry_snapshot(saved)


@retry_on_db_lock(base_delay=0.04, message="个人记忆正在更新，请稍后重试。")
@transaction.atomic
def maintain_entries(user_id, action, snapshots, statement="", *, kind=None):
    """Apply one editorial change to exactly the entries and revisions the tool read."""
    ids = [note["entry_id"] for note in snapshots]
    if (not ids or len(set(ids)) != len(ids) or action not in {"delete", "merge", "rewrite"}
            or (action == "rewrite" and (len(ids) != 1 or not statement))
            or (action == "merge" and len(ids) < 2)):
        raise ValueError("Rewrite one ref with a statement, merge at least two distinct refs, or delete specific refs.")
    if kind is not None and kind not in Entry.Kind.values:
        raise ValueError("Choose knowledge or preference.")
    _lock_owner(user_id)
    items = {str(row.pk): row for row in Entry.objects.filter(user_id=user_id, pk__in=ids).defer("embedding")}
    if any(key not in items or str(items[key].revision) != note["revision"] for key, note in zip(ids, snapshots)):
        raise MemoryConflict("A referenced memory changed. Read its current version and review it again.")
    invalidated = {key: str(row.revision) for key, row in items.items()}
    kept = None
    if action == "delete":
        Entry.objects.filter(user_id=user_id, pk__in=ids).delete()
    else:
        existing_address = next((row for row in items.values() if row.key == ADDRESS_KEY), None)
        text = _complete_note(statement or (existing_address or items[ids[0]]).text)
        key = _key(text)
        # Keep the existing identity of the canonical entry even if refs arrived in the opposite order.
        keep = next((items[i] for i in ids if items[i].key == key), items[ids[0]])
        kind = Entry.Kind.PREFERENCE if key == ADDRESS_KEY else (kind or keep.kind)
        kept = entry_snapshot(_save(user_id, text, kind, item=keep, source=keep.source_message, collapse_addresses=False))
        if kept["revision"] == invalidated[kept["entry_id"]]:
            del invalidated[kept["entry_id"]]
        Entry.objects.filter(user_id=user_id, pk__in=[i for i in ids if i != kept["entry_id"]]).delete()
    return {"kind": "memory_maintenance", "action": action, "affected": len(ids),
            "kept": kept, "invalidated": invalidated}


@retry_on_db_lock(base_delay=0.04, message="个人记忆正在更新，请稍后重试。")
@transaction.atomic
def edit_entries(user_id: int, action: str, data) -> None:
    _lock_owner(user_id)
    if action == "clear":
        if data.get("version") != document_version(list_entries(user_id)):
            raise MemoryConflict("记忆已更新，请重新载入后再操作。")
        Entry.objects.filter(user_id=user_id).delete()
    elif action == "add":
        _save(user_id, data.get("text", ""), data.get("kind", ""))
    elif action in ("edit", "delete"):
        from django.http import Http404
        try:
            item = Entry.objects.get(user_id=user_id, pk=uuid.UUID(data.get("id", "")))
        except (ValueError, AttributeError, Entry.DoesNotExist):
            raise Http404
        if data.get("revision") != str(item.revision):
            raise MemoryConflict("记忆已更新，请重新载入后再操作。")
        if action == "delete":
            _delete(item)
        else:
            _save(user_id, data.get("text", ""), data.get("kind", ""), item=item)
    else:
        raise ValueError("未知的记忆操作。")


def _find_one(user_id: int, query: str) -> Entry | None:
    needle = _normal(query)
    if not needle:
        return None
    entries = list_entries(user_id)
    exact = [e for e in entries if needle in (_normal(e.text), _alias(e.text))]
    matches = exact or [e for e in entries if needle in _normal(e.text)]
    return matches[0] if len(matches) == 1 else None


def _save_alias(source: Message, change: AliasChange) -> Entry | None:
    """以简称为键更新。旧版自由文本也可就地更正，显式改名时只替换同一设备的旧简称。"""
    uid = source.conversation.user_id
    text = change.note()
    key = _key(text)
    matching, renamed, other_names = [], [], set()
    for entry in Entry.objects.filter(user_id=uid, kind=Entry.Kind.KNOWLEDGE):
        binding = definition(entry.text)
        if entry.key == key or binding and same_name(binding.short, change.short):
            matching.append(entry)
        elif binding and change.naming_short and same_name(binding.full, change.full):
            if same_name(binding.short, change.rejected) or (change.replaces_short and not change.rejected):
                renamed.append(entry)
                other_names.add(_normal(binding.short))
    if not change.rejected and matching:
        renamed = []  # 用户确认的简称已存在，保留这个设备其他有效的叫法。
    elif not change.rejected and len(other_names) > 1:
        return None
    candidates = matching + renamed
    item = next((row for row in matching if row.key == key), candidates[0] if candidates else None)
    saved = _save(uid, text, Entry.Kind.KNOWLEDGE, item=item, source=source)
    duplicates = [row.pk for row in candidates if row.pk != saved.pk]
    if duplicates:
        Entry.objects.filter(user_id=uid, pk__in=duplicates).delete()
    return saved


def apply_teaching(source: Message, instruction: Teaching, *, english: bool) -> str:
    """在写入聊天消息的同一事务中保存，用户身份来自会话。"""
    uid = source.conversation.user_id
    if instruction.action == "clarify_alias":
        return ("Which device and short name go together? Please give both, for example “Sky Two means the east platform”."
                if english else "你要更正的是哪台设备的简称？请把设备全称和简称一起告诉我，例如「蓝湾飞舟二号车简称蓝二」。")
    _lock_owner(uid)
    saved_prefix = "Saved to your personal memory:\n\n" if english else "已记入你的个人记忆：\n\n"
    if instruction.action == "address":
        name = instruction.text
        note = f"Please call me “{name}”." if english else f"请称呼我为「{name}」。"
        _save(uid, note, Entry.Kind.PREFERENCE, source=source)
        return (f"I’ll call you {name}. This preference is saved to your personal memory." if english
                else f"好的，{name}。这个称呼已记入你的个人记忆。")
    if instruction.action == "forget_address":
        addresses = _address_entries(list_entries(uid))
        if addresses and (not instruction.text or _normal(instruction.text) == _normal(preferred_name(addresses[0].text) or "")):
            Entry.objects.filter(user_id=uid, pk__in=[row.pk for row in addresses]).delete()
            return "Removed your preferred name from your personal memory." if english else "已从你的个人记忆删除这个称呼。"
        return "Your personal memory has no matching preferred name." if english else "你的个人记忆里没有这个称呼。"
    if instruction.alias_change:
        saved = _save_alias(source, instruction.alias_change)
        if saved is None:
            return ("This device has several saved names. Which old name should change to which new name?"
                    if english else "这台设备已保存多个简称。你想改哪一个？例如「青杉转盘的简称从青盘改为杉盘」。")
        conversation = source.conversation
        context = dict(conversation.agent_context) if isinstance(conversation.agent_context, dict) else {}
        # 下一句可能只有“那它呢”。仅保留条目 ID，回答时仍按账号读取最新文本。
        pending = context.get("taught_alias_ids", [])
        context["taught_alias_ids"] = list(dict.fromkeys([str(saved.pk), *pending]))[:8]
        conversation.agent_context = context
        conversation.save(update_fields=["agent_context"])
        return saved_prefix + saved.text
    item = None
    if instruction.action in ("forget", "replace"):
        item = _find_one(uid, instruction.old or instruction.text)
        if item is None:
            return ("I couldn't identify one matching memory. Open My memory to choose the entry."
                    if english else "没有找到唯一匹配的记忆，请到「我的记忆」选择具体条目。")
    if instruction.action == "forget":
        _delete(item)
        return "Removed that entry from your personal memory." if english else "已从你的个人记忆删除这条记忆。"
    text = instruction.text
    if item and _normal(instruction.old) != _normal(item.text) and not _alias(text):
        # "把记忆里的松林厅改成云杉厅"替换原句中的地点，保留是哪一个班组的约定。
        old = instruction.old.strip(" ‘“\"'「」”’")
        if _normal(old) == _alias(item.text):
            text = f"{old}指{text}" if re.search(r"[\u3400-\u9fff]", item.text) else f"{old} means {text}"
        else:
            updated, count = re.subn(re.escape(old), lambda _: text, item.text, count=1, flags=re.I)
            if not count:
                return ("Open My memory to edit the complete entry." if english
                        else "请打开「我的记忆」编辑这条记忆的完整内容。")
            text = updated
    kind = item.kind if item else Entry.Kind.KNOWLEDGE
    if not item and _PREFERENCE.search(text) and not _alias(text):
        kind = Entry.Kind.PREFERENCE
    saved = _save(uid, text, kind, item=item, source=source)
    return saved_prefix + saved.text


def recall(user_id: int, question: str, previous=(), *, limit=4, max_chars=3000, include_all=False,
           preferences_only=False) -> list[dict]:
    """取少量常用偏好和与本轮主题匹配的知识，无需额外的推理请求。
    preferences_only=True：只取回答偏好，给有其他人在场的对话用，不带任何人的知识类记忆。"""
    query = _normal(question)
    terms = [t for t in query_terms(query) if t not in {"什么", "我们", "一个", "怎么", "the", "what", "for", "and", "how", "is", "my"}]
    ranked = []
    previous_ids = set(previous)
    entries = list_entries(user_id)
    addresses = _address_entries(entries)
    superseded = {row.pk for row in addresses[1:]}
    for item in entries:
        if item.pk in superseded:
            continue
        if preferences_only and item.kind != Entry.Kind.PREFERENCE:
            continue
        is_address = bool(addresses and item.pk == addresses[0].pk)
        text = _normal(item.text)
        alias = _alias(text)
        score = sum(len(t) for t in terms if (re.search(r"\b" + re.escape(t) + r"\b", text) if t.isascii() else t in text))
        if alias and alias in query:
            score += 32
        if str(item.pk) in previous_ids:
            score += 2
        if include_all or is_address or score or item.kind == Entry.Kind.PREFERENCE:
            ranked.append((is_address, score, item.kind == Entry.Kind.PREFERENCE, item))
    ranked.sort(key=lambda row: row[:3], reverse=True)
    result, chars = [], 0
    for _, _, _, item in ranked:
        if len(result) >= limit:
            break
        if chars + len(item.text) <= max_chars:
            result.append(entry_snapshot(item))
            chars += len(item.text)
    return result


def current_revisions(user_id: int, ids) -> dict:
    if not ids:
        return {}
    try:
        current = Entry.objects.filter(user_id=user_id, pk__in=[uuid.UUID(k) for k in ids]).values_list("pk", "revision")
        return {str(pk): str(revision) for pk, revision in current}
    except (ValueError, TypeError, AttributeError):
        return {}


def refs_current(user_id: int, refs: dict) -> bool:
    return isinstance(refs, dict) and current_revisions(user_id, refs) == refs


def snapshots_current(user_id: int, snapshots: list[dict]) -> bool:
    try:
        keys = [uuid.UUID(item["entry_id"]) for item in snapshots]
        rows = Entry.objects.filter(user_id=user_id, pk__in=keys)
        current = {str(row.pk): (str(row.revision), row.text, PERSONAL_SOURCE + row.get_kind_display())
                   for row in rows}
        return all(current.get(item["entry_id"]) == (item["revision"], item["text"], item["source"])
                   for item in snapshots)
    except (KeyError, ValueError, TypeError, AttributeError):
        return False
