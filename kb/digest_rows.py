"""Validate Digest model rows, preserving verified cells during one local repair."""

import json
import math

from .tracker import parse_llm_json


def _empty(value):
    return value is None or isinstance(value, str) and not value.strip()


def _issue(row, fields, required):
    if not isinstance(row, dict):
        return "需要 JSON 对象", list(fields)
    invalid = []
    for field in fields:
        value = row.get(field)
        if (field in required and _empty(value)) or (
            value is not None
            and (
                type(value) not in (str, int, float, bool)
                or isinstance(value, str)
                and len(value) > 4000
                or isinstance(value, float)
                and not math.isfinite(value)
            )
        ):
            invalid.append(field)
    if invalid:
        return "不可缺列为空，或值不是有效的标量", invalid
    if all(_empty(row.get(k)) for k in fields):
        return "整行为空", list(fields)
    return "", []


def _read(text):
    data = parse_llm_json(text)
    if not isinstance(data.get("rows"), list):
        raise ValueError("模型未返回完整的追踪表行。")
    return data["rows"]


def _message(index, reason, labels):
    return f"结果第 {index + 1} 行，列「{'、'.join(labels)[:120]}」{reason}，本次没有写入。"


def validated_rows(messages, fields, required, infer, heartbeat):
    """Missing optional fields mean null. Never skip, reorder or replace an already valid row."""
    text, _ = infer(messages, structured_rows=True)
    try:
        rows = _read(text)
    except ValueError:
        heartbeat()
        text, _ = infer(
            [
                *messages,
                {"role": "user", "content": "上一次没有返回完整的 JSON。请只返回含 rows 数组的 JSON 对象。"},
            ],
            structured_rows=True,
        )
        rows = _read(text)
    pending = []
    for i, row in enumerate(rows):
        reason, invalid = _issue(row, fields, required)
        if reason:
            keep = {k: row[k] for k in fields if isinstance(row, dict) and k not in invalid and k in row}
            pending.append({"row_number": i + 1, "reason": reason, "repair_columns": invalid, "known": keep})
    if pending:
        first = pending[0]
        failure = _message(first["row_number"] - 1, first["reason"], first["repair_columns"])
        request = (
            '只修复以下错误，按列出的顺序为每项返回一行 {"rows":[{列名:值}]}，只填 repair_columns。'
            "known 是已验证的同一行字段，不得改写。行号从 1 开始，不要返回其他行或合并、删除行。"
            + json.dumps(pending, ensure_ascii=False)
        )
        heartbeat()
        try:
            text, _ = infer([*messages, {"role": "user", "content": request}], structured_rows=True)
            repaired = _read(text)
        except ValueError as exc:
            raise ValueError(failure) from exc
        if len(repaired) != len(pending):
            raise ValueError(failure)
        for task, patch in zip(pending, repaired):
            i, known = task["row_number"] - 1, task["known"]
            if (
                not isinstance(patch, dict)
                or set(task["repair_columns"]) - patch.keys()
                or any(patch[k] != v for k, v in known.items() if k in patch)
            ):
                raise ValueError(_message(i, task["reason"], task["repair_columns"]))
            # The model may repeat valid fields or include explanatory keys.
            # Only the requested cells can be filled, never replace accepted data.
            row = {**known, **{k: patch[k] for k in task["repair_columns"]}}
            reason, invalid = _issue(row, fields, required)
            if reason:
                raise ValueError(_message(i, reason, invalid))
            rows[i] = row
    return [{key: row.get(key) for key in fields} for row in rows]
