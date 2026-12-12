"""Repeating tracker fields. Keep source JSON for review and index its approved rows in SQL."""
import json
import math
import re
from datetime import date, time

from django.db import transaction
from django.utils import timezone

from .active_fields import visible_fields


def specs(fields):
    return [f for f in fields if f.get("type") == "subtable" and not f.get("spreadsheet")]


def available_details(tracker):
    if not tracker or not tracker.enabled:
        return []
    visible = set(visible_fields(tracker.kb, tracker))
    return [f for f in specs(tracker.fields) if f["label"] in visible]


def inherited_fields(tracker):
    if tracker is None:
        return []
    details = {f["label"] for f in specs(tracker.fields)}
    return [k for k in visible_fields(tracker.kb, tracker) if k not in details]


def configure(fields, raw, previous=()):
    """An absent parameter preserves existing schemas for older forms and API clients."""
    labels = {f["label"] for f in fields if not f.get("spreadsheet")}
    if raw is None:
        data = [f for f in specs(previous) if f["label"] in labels]
    else:
        data = json.loads(raw or "[]")
    if not isinstance(data, list):
        raise ValueError("明细子表配置格式无效。")
    used, result = {f["label"] for f in fields}, {}
    for obj in data:
        name = obj.get("label") if isinstance(obj, dict) else None
        if not isinstance(name, str) or name not in labels or name in result:
            raise ValueError("每个明细子表需要对应一个不同的抽取字段。")
        cols = obj.get("fields")
        if not isinstance(cols, list) or not cols:
            raise ValueError(f"请为「{name}」添加明细列。")
        names, cleaned = set(), []
        for col in cols:
            key = col.get("label") if isinstance(col, dict) else None
            kind = col.get("type", "text") if isinstance(col, dict) else None
            if (not isinstance(key, str) or not 1 <= len(key.strip()) <= 80 or
                    key.strip().startswith("$") or re.search(r'[<>\x00-\x1f]', key) or
                    kind not in ("text", "number", "date", "time")):
                raise ValueError(f"「{name}」明细列名或类型无效。")
            key = key.strip()
            if key in used or key in names:
                raise ValueError(f"「{key}」与主表字段或其他明细列重名。")
            names.add(key)
            cleaned.append({"label": key, "type": kind})
        result[name] = {"label": name, "type": "subtable", "fields": cleaned, "date_field": obj.get("date_field", "")}
    for spec in result.values():
        day = spec["date_field"]
        if not isinstance(day, str) or (day and day not in labels - result.keys()):
            raise ValueError("明细子表的统计日期必须是主表的普通字段。")
    return [result.get(f["label"], f) for f in fields]


def detail_instructions(fields):
    tables = specs(fields)
    if not tables:
        return ""
    return ("以下明细子表字段不受普通单元格长度限制。每个子表必须返回 JSON 对象数组，每个出现的项目一行，"
            "包括正常、异常和重复项目。仅使用指定明细列名，不重复主表字段。没有项目时返回 []，不省略或合并项目。"
            "日期用 YYYY-MM-DD，数字用纯数值，单位单列。保留非数值原文（如 <0.1），缺失用 null，禁止补 0。"
            "明细结构：" + json.dumps({f["label"]: {c["label"]: c["type"] for c in f["fields"]} for f in tables},
                                    ensure_ascii=False))


def _entries(value, columns=()):
    """Read arrays, single objects, wrapped arrays and legacy metric-name dictionaries."""
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return []
        value = json.loads(value)
    if value is None or value == {}:
        return []
    if isinstance(value, dict):
        if len(value) == 1 and isinstance(next(iter(value.values())), list):
            value = next(iter(value.values()))
        elif (any(k in columns for k in value) or
              (not columns and any(k in value for k in ("项目", "名称", "指标", "指标名称", "name", "item")))):
            value = [value]
        else:
            key = next((k for k in columns if k in ("项目", "名称", "指标", "指标名称", "name", "item")),
                       next(iter(columns), "指标名称"))
            number = next((k for k in columns if k in ("数值", "结果", "检测数值", "value")),
                          next((k for k in columns if k != key), "数值"))
            if number == key and any(not isinstance(item, dict) for item in value.values()):
                raise ValueError("键值格式需要独立的名称列和数值列。")
            rows = []
            for name, item in value.items():
                if isinstance(item, dict):
                    if key in item and item[key] != name:
                        raise ValueError("项目名与明细字段冲突。")
                    rows.append({key: name, **item})
                else:
                    rows.append({key: name, number: item})
            value = rows
    if not isinstance(value, list) or any(not isinstance(r, dict) or not r for r in value):
        raise ValueError("请提供由明细对象组成的 JSON 数组。")
    return value


def _checked_entries(value, keys):
    rows = _entries(value, keys)
    allowed = set(keys)
    for row in rows:
        if not row.keys() & allowed or any(isinstance(v, (list, dict)) for v in row.values()):
            raise ValueError("明细缺少匹配的列名或包含多层数据。")
    return rows


def normalize_detail(value, field):
    keys = [c["label"] for c in field["fields"]]
    try:
        return json.dumps(_checked_entries(value, keys), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError) as error:
        raise ValueError(f"「{field['label']}」明细格式无效，请检查列名和 JSON 数组。") from error


def display_detail(value, field):
    keys = [c["label"] for c in field["fields"]]
    try:
        rows = _checked_entries(value, keys)
        return {"columns": keys, "rows": [[r.get(k) for k in keys] for r in rows], "count": len(rows)}
    except (ValueError, TypeError, RecursionError):
        return {"columns": keys, "rows": [], "count": 0, "error": "明细格式不匹配，请检查原值。"}


def _kind(value):
    if isinstance(value, bool):
        return "text"
    try:
        if math.isfinite(float(value)):
            return "number"
    except (TypeError, ValueError, OverflowError):
        pass
    if isinstance(value, str):
        for kind, parse in (("date", date.fromisoformat), ("time", time.fromisoformat)):
            try:
                parse(value)
                return kind
            except ValueError:
                pass
    return "text"


def infer_fields(rows, label):
    """Bounded local inference; never send historical records to a model."""
    from django.db.models import TextField
    from django.db.models.functions import Cast
    from .tracker_query import TrackerText
    kinds = {}
    samples = (rows.filter(status="done").annotate(sample=Cast(TrackerText(label, "values"), TextField()))
               .exclude(sample__isnull=True).exclude(sample="").order_by("-pk").values_list("sample", flat=True)[:30])
    for value in samples:
        try:
            entries = _entries(value)
        except (ValueError, TypeError, RecursionError):
            continue
        for item in entries:
            for name, v in item.items():
                seen = kinds.setdefault(name, set())
                if v not in (None, ""):
                    seen.add(_kind(v))
    if not kinds:
        raise ValueError("未找到可识别的 JSON 明细，请手动添加明细列。")
    return [{"label": k, "type": next(iter(v)) if len(v) == 1 else "text"} for k, v in kinds.items()]


@transaction.atomic
def save_configuration(tracker, fields, instruction):
    """Reindex legacy cells without OCR. Invalid historic values stay available for correction."""
    from .models import KbTracker
    old = tracker.fields
    version = tracker.schema_version
    changed = old != fields
    tracker.fields, tracker.instruction = fields, instruction
    if changed:
        tracker.schema_version += 1
    if not KbTracker.objects.filter(pk=tracker.pk, schema_version=version).update(
            fields=fields, instruction=instruction, schema_version=tracker.schema_version, updated_at=timezone.now()):
        raise ValueError("追踪表字段已变化，请刷新后重试。")
    if not changed or not (specs(old) or specs(fields)):
        return 0
    invalid = 0
    details = specs(fields)
    for row in tracker.rows.only("pk", "values", "proposed_values").iterator(chunk_size=100):
        for target in (row.values, row.proposed_values):
            for f in details:
                name = f["label"]
                if name not in target or target[name] in (None, ""):
                    continue
                try:
                    target[name] = normalize_detail(target[name], f)
                except ValueError:
                    invalid += 1
        # Writing approved values refreshes the projection, including inherited fields.
        tracker.rows.filter(pk=row.pk).update(values=row.values, proposed_values=row.proposed_values)
    return invalid
