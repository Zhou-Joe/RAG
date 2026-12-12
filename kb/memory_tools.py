"""Authenticated chat tools for reading and maintaining one user's agent.md."""
from __future__ import annotations

import json
from threading import RLock
from types import SimpleNamespace
from typing import Literal
from uuid import UUID

from langchain_core.tools import tool
from pydantic.json_schema import SkipJsonSchema

from .db_retry import retry_on_db_lock
from .memory_search import SearchResult, _lexical, search_memories
from .models import Message
from .personal_memory import (
    MemoryLookupChanged, _normal, catalog_revisions, maintain_entries, memory_page, memory_source_text,
    save_taught_excerpt, teaching_source,
)


MEMORY_READ_INSTRUCTIONS = """
直接用已注入的账号记忆。complete=false 且缺少相关背景时用 search_personal_memory；整体整理可用 list_all=true 和 next_cursor 读全。用户只问记得什么时只读。"""
MEMORY_INSTRUCTIONS = """
用户亲自提供或纠正长期事实、称呼或偏好时用 save_personal_memory，保留主语、否定和条件，每个独立事实写成一句 statement。临时要求、猜测、附件示例、秘密和他人隐私不主动保存，尊重拒绝保存。纠正用现有 ref 和 replaces 或 rewrite，可改主语、类别；重复或矛盾条目一次 merge，删除用 delete。完整目录中新增独立事实可直接 separate=true。遇到 review_required 时沿用等价条目、更新旧条目或确认独立后另存；按失败原因修正，saved=true 才确认完成。"""


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def maintenance_receipt(change, english):
    count = change["affected"]
    if change["action"] == "delete":
        return f"Removed {count} {'entry' if count == 1 else 'entries'} from your personal memory." if english else f"已从你的个人记忆删除 {count} 条记忆。"
    if change["action"] == "merge":
        prefix = f"Merged {count} entries in your personal memory." if english else f"已将你的个人记忆中的 {count} 条记忆合并为一条。"
    else:
        prefix = "Updated an entry in your personal memory." if english else "已更新你的个人记忆中的一条记忆。"
    return prefix + "\n\n" + change["kept"]["text"]


def make_memory_tools(user_id, conversation_id, message_id, user_text, notes, *, catalog_complete=False, external=False,
                      others_can_read=False):
    """external=True: the turn comes from a channel that stores no messages (Teams), so there is no stored
    message to check against. The text is the one the channel itself took from the verified sender.
    others_can_read=True: a turn in a chat that other people read. The writer saves what the sender asks to keep
    without looking the rest of the memory up, so that none of it comes before a model whose reply they read."""
    known = {f"M{i}": note for i, note in enumerate(notes, 1)}
    refs = {note["revision"]: ref for ref, note in known.items()}
    known.update({"R" + note["revision"]: note for note in notes})
    catalog = {note["entry_id"]: note for note in notes} if catalog_complete else None
    reviewed = {}
    lock = RLock()
    last_lookup = None

    @retry_on_db_lock(base_delay=0.04, message="个人记忆正在更新，请稍后重试。")
    def lookup(query, *, use_context=False):
        nonlocal last_lookup
        with lock:
            cached = last_lookup
            current = list(catalog.values()) if catalog is not None else None
        if use_context and current is not None:
            revisions = {UUID(note["revision"]) for note in current}
            if revisions == catalog_revisions(user_id):
                rows = [SimpleNamespace(pk=note["entry_id"], text=note["text"]) for note in current]
                scores, exact = _lexical(rows, _normal(query[:1500]))
                candidates = sorted((note for note in current if note["entry_id"] in scores),
                                    key=lambda note: (note["entry_id"] in exact, scores[note["entry_id"]]), reverse=True)
                return SearchResult(candidates[:5], revisions, "context")
        if cached and cached[0] == query and cached[1].mode != "hybrid_partial" and cached[1].revisions == catalog_revisions(user_id):
            return cached[1]
        result = search_memories(user_id, query)
        with lock:
            last_lookup = (query, result)
        return result

    def matches(notes, mode):
        rows = []
        with lock:
            for note in notes:
                revision = note["revision"]
                ref = refs.setdefault(revision, "R" + revision)
                known[ref] = note
                if mode == "updated" and catalog is not None:
                    catalog[note["entry_id"]] = note
                rows.append({"ref": ref, "category": note["source"], "text": note["text"]})
        return {"mode": mode, "memories": rows}

    @tool(response_format="content_and_artifact")
    def search_personal_memory(query: str = "", list_all: bool = False, cursor: str = "",
                               inspect_ref: str = "") -> tuple[str, dict | None]:
        """Search this user's memories. To organize all entries, use list_all=true and page with next_cursor.
        Use inspect_ref to see the original teaching message for one current ref when the meaning is unclear.
        """
        if not external and not Message.objects.filter(
                pk=message_id, role=Message.Role.USER, conversation_id=conversation_id,
                conversation__user_id=user_id, conversation__user__is_active=True).exists():
            return _json({"memories": [], "reason": "This chat is unavailable."}), None
        if inspect_ref:
            with lock:
                note = known.get(inspect_ref)
            if not note:
                return _json({"memories": [], "reason": "Unknown ref. Read the current list."}), None
            original = memory_source_text(user_id, note)
            return _json({"ref": inspect_ref, "original_user_message": original}), {
                "memory_matches": [note] if original else [], "memory_review": True}
        if list_all:
            try:
                page, next_cursor = memory_page(user_id, cursor)
            except ValueError as exc:
                return _json({"memories": [], "reason": str(exc)}), None
            return _json({**matches(page, "list"), "next_cursor": next_cursor}), {"memory_matches": page, "memory_review": True}
        if not query.strip():
            return _json({"memories": [], "reason": "Supply a search query or set list_all=true."}), None
        result = lookup(query)
        return _json(matches(result.notes, result.mode)), {"memory_matches": result.notes}

    @tool(response_format="content_and_artifact")
    def save_personal_memory(statement: str = "", kind: Literal["knowledge", "preference"] | None = None,
                             action: Literal["save", "rewrite", "merge", "delete"] = "save",
                             refs: list[str] | None = None, replaces: str = "", separate: bool = False,
                             quote: SkipJsonSchema[str] = "",
                             old_fragment: SkipJsonSchema[str] = "") -> tuple[str, dict | None]:
        """保存独立 statement；纠正用 replaces，或 rewrite 加一个 refs 和新 statement。
        merge 用两个以上 refs，可给合并后的 statement；delete 删除指定 refs。kind 省略则保留。
        独立新事实在完整目录或 review_required 核对后可用 separate=true 一次保存。
        """
        try:
            teaching_source(user_id, conversation_id, message_id, user_text,
                            quote if action == "save" and not statement else "", external=external)
            if action != "save":
                with lock:
                    selected = [known.get(ref) for ref in refs or []]
                if not all(selected):
                    raise ValueError("Unknown memory ref. Read the current list.")
                change = maintain_entries(user_id, action, selected, statement, kind=kind)
                with lock:
                    if catalog is not None:
                        for identity in change["invalidated"]:
                            catalog.pop(identity, None)
                payload = {"saved": True, "action": action, "affected": change["affected"]}
                if change["kept"]:
                    payload["memory"] = matches([change["kept"]], "updated")["memories"][0]
                return _json(payload), change
            if refs:
                raise ValueError("For a correction, pass one ref as replaces. To organize existing entries, choose an action.")
            wording = (statement or quote).strip()
            if not wording:
                raise ValueError("Write a standalone statement.")
            with lock:
                target = known.get(replaces)
            if replaces and not target:
                raise ValueError("Unknown memory ref. Look up the current entry first.")
            if target:
                note = save_taught_excerpt(user_id, conversation_id, message_id, user_text, quote, kind,
                                           target, old_fragment, statement=statement, external=external)
                return _json({"saved": True, **matches([note], "updated")["memories"][0]}), note
            query = user_text if len(wording) < 10 else wording
            if others_can_read:
                # No lookup here: what it found would sit in front of a model whose reply other people read.
                note = save_taught_excerpt(user_id, conversation_id, message_id, user_text, quote, kind,
                                           statement=statement, external=external)
                return _json({"saved": True, **matches([note], "updated")["memories"][0]}), note
            for attempt in range(2):
                result = lookup(query, use_context=True)
                same = any(_normal(note["text"]) == _normal(wording) for note in result.notes)
                if result.notes and not same:
                    versions = frozenset(note["revision"] for note in result.notes)
                    with lock:
                        previous = reviewed.get((wording, kind))
                        reviewed[(wording, kind)] = versions
                    if not separate or (result.mode != "context" and versions != previous):
                        payload = matches(result.notes, result.mode)
                        payload.update(saved=False, review_required=True,
                                       reason="Already covered? Keep it. Correction? Use replaces. Independent? Retry this statement with separate=true.")
                        return _json(payload), {"memory_matches": result.notes}
                try:
                    note = save_taught_excerpt(user_id, conversation_id, message_id, user_text, quote, kind,
                                               statement=statement, lookup_revisions=result.revisions,
                                               external=external)
                    return _json({"saved": True, **matches([note], "updated")["memories"][0]}), note
                except MemoryLookupChanged:
                    if attempt:
                        raise
        except ValueError as exc:
            return _json({"saved": False, "reason": str(exc)}), None

    return search_personal_memory, save_personal_memory


def make_memory_tool(user_id, conversation_id, message_id, user_text, notes):
    return make_memory_tools(user_id, conversation_id, message_id, user_text, notes)[1]
