"""Repeating tracker fields. Keep source JSON for review and index its approved rows in SQL."""
import json
import math
import re
from copy import deepcopy
from datetime import date, time

from django.db import transaction
from django.utils import timezone

from .active_fields import visible_fields
from .tracker_detail_dates import default_date_field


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


def detail_parents(tracker, rows):
    """The parent projection cannot bypass a narrower source document field selection."""
    from .models import Document
    restricted = Document.objects.filter(tracker_item__tracker=tracker, kb__active_fields__isnull=False).exclude(kb=tracker.kb)
    return rows.exclude(item_id__in=restricted.values("tracker_item_id")).exclude(
        document__kb__active_fields__isnull=False, document__kb__parent=tracker.kb)


def detail_selection(tracker, columns, subtable=""):
    """Resolve a visible repeating field supplied as a column by a chat tool."""
    if not columns or not isinstance(columns, list) or not all(isinstance(c, str) for c in columns):
        return subtable, columns
    details = available_details(tracker)
    if not details:
        return subtable, columns
    named = [f for f in details if f["label"] in columns]
    if not named:
        if subtable:
            return subtable, columns
        # Only infer from fields absent from the parent and unique to one visible schema.
        missing = set(columns).difference(inherited_fields(tracker))
        if not missing:
            return subtable, columns
        candidates = [f["label"] for f in details if missing.issubset(c["label"] for c in f["fields"])]
        if len(candidates) > 1:
            raise ValueError("多个子表含有这些列，请用 subtable 指定其中一个。" + "、".join(candidates))
        return (candidates[0] if candidates else subtable), columns
    if len(named) > 1 or (subtable and subtable != named[0]["label"]):
        raise ValueError("请分别用 subtable 指定一张明细子表，columns 只选其明细列或继承的主表字段。")
    label = named[0]["label"]
    children = [c["label"] for c in named[0]["fields"]]
    selected = [c for c in columns if c != label]
    if not any(c in children for c in selected):
        # Preserve requested parent columns. lookup reports any unselected fields.
        selected.extend(children[:max(0, 12 - len(selected))])
    return label, selected or None


def requested_columns(instruction):
    """A standalone header list on line one specifies the exact names and order."""
    line = instruction.strip().partition("\n")[0].strip()
    prefix = re.match(r"^(?:子表)?(?:列名|字段名?|表头|列|columns?)\s*[:：]\s*", line, re.I)
    if prefix:
        line = line[prefix.end():]
    names = [name.strip() for name in re.split(r"[,，、|\t]", line.strip("|"))]
    if not prefix and (len(names) < 2 or any(
            len(name) > 24 or re.search(r"[。；;:：！？?!]|包含|提取|抽取|请|必须|需要|例如|不要|每项|每行|只要|以内|等$"
                                         r"|\b(?:please|include|extract|only|each|must)\b", name, re.I)
            for name in names)):
        return []
    if any(not name or len(name) > 80 or name.startswith("$") or re.search(r"[<>\x00-\x1f]", name)
           for name in names) or len(set(names)) != len(names):
        if prefix:
            raise ValueError("请检查子表列名，列名不能为空或重复。")
        return []
    return names


def column_names(field):
    return [c.get("caption", c["label"]) for c in field["fields"]]


def instruction_schema(spec, parents):
    """Also handle requirements saved before the header-list convention."""
    names = requested_columns(spec.get("instruction", ""))
    if not names:
        return spec
    previous = {c.get("caption", c["label"]): c["type"] for c in spec["fields"]}
    columns = []
    for name in names:
        # SQL also projects the parent fields onto each detail. Store names
        # separately on collision, but keep the requested header in the UI.
        key = _child_name(name, parents)
        column = {"label": key, "type": previous.get(name, "text")}
        if key != name:
            column["caption"] = name
        columns.append(column)
    if len({c["label"] for c in columns}) != len(columns):
        raise ValueError("请检查子表列名，列名不能为空或重复。")
    return {**spec, "auto": False, "fields": columns}


def configure(fields, raw, previous=()):
    """An absent parameter preserves existing schemas for older forms and API clients."""
    labels = {f["label"] for f in fields if not f.get("spreadsheet")}
    existing = {f["label"]: f for f in specs(previous)}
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
        if obj.get("auto") is True or "fields" not in obj or (raw is None and obj.get("auto") is False):
            # The form only selects a parent and optionally supplies a requirement.
            # Read the current schema server-side, never from a stale browser tab.
            prior = existing.get(name, {})
            hint = obj.get("instruction", prior.get("instruction", ""))
            if not isinstance(hint, str) or len(hint.strip()) > 1500:
                raise ValueError("明细子表的补充提示最多 1500 个字符。")
            result[name] = instruction_schema({
                "label": name, "type": "subtable", "auto": True, "instruction": hint.strip(),
                "fields": [dict(c) for c in prior.get("fields", [])]}, used)
            continue
        # Retain support for explicit schemas submitted by older clients.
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
        if obj.get("auto") is False:
            hint = obj.get("instruction", "")
            if not isinstance(hint, str) or len(hint.strip()) > 1500:
                raise ValueError("明细子表的补充提示最多 1500 个字符。")
            result[name].update(auto=False, instruction=hint.strip())
    for spec in result.values():
        if spec.get("auto") or "date_field" not in spec:
            prior = existing.get(spec["label"], {})
            explicit = "" if prior.get("auto_date") else prior.get("date_field", "")
            date_field = default_date_field(fields, result, explicit)
            spec["date_field"] = date_field
            spec["auto_date"] = not explicit or explicit != date_field
            # A new parent field must never be shadowed by an older child column.
            if spec.get("auto"):
                for col in spec["fields"]:
                    col["label"] = _child_name(col["label"], used)
            continue
        day = spec["date_field"]
        if not isinstance(day, str) or (day and day not in labels - result.keys()):
            raise ValueError("明细子表的统计日期必须是主表的普通字段。")
    return [result.get(f["label"], f) for f in fields]


def automatic(field):
    # Previously hand-configured columns are useful vocabulary for new extractions too.
    return field.get("auto", field.get("type") == "subtable")


def detail_instructions(fields):
    tables = specs(fields)
    if not tables:
        return ""
    rules = [
        "明细子表不受普通单元格长度限制。每个子表返回 JSON 对象数组，每项一行，保留正常、异常和重复项。"
        "无明细返回 []。日期用 YYYY-MM-DD，数值与单位分列，保留非数值原文（如 <0.1），缺失用 null，禁止补 0。",
        "不要重复主表字段。行内各列的值为单个值，不要嵌套对象或数组。",
    ]
    for field in tables:
        columns = {c.get("caption", c["label"]): c["type"] for c in field["fields"]}
        label = field["label"]
        if not automatic(field):
            rule = f"「{label}」仅使用指定明细列名：" + json.dumps(columns, ensure_ascii=False)
            rule += "。每行按此顺序包含全部指定列，缺失填 null，不添加其他列。"
            if field.get("instruction"):
                rule += "抽取要求：" + field["instruction"]
            rules.append(rule)
            continue
        rule = (f"「{label}」根据原文表头和内容自动确定简短、稳定的列名。每个项目的名称放在同一列中，"
                "不要把不同项目的名称作为列名。保留每项的全部信息，同一含义使用相同列名。")
        if columns:
            rule += ("本子表的历史列名和类型：" + json.dumps(columns, ensure_ascii=False) +
                     "。优先执行本次抽取要求，未指定时同义表头沿用历史列名。新增的检查项目或条目另起一行，"
                     "只有新属性才加列。本次没有的历史列可省略，禁止补写其他报告的项目或数值。")
        if field.get("instruction"):
            rule += "。补充要求（指定的列每行必须包含，原文缺失填 null）：" + field["instruction"]
        rules.append(rule)
    return "\n".join(rules)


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


def _child_name(name, parents):
    name = name.strip()
    if not name or len(name) > 80 or name.startswith("$") or re.search(r'[<>\x00-\x1f]', name):
        raise ValueError("明细列名无效，请检查明细内容。")
    # The projection joins parent columns by name. Preserve a colliding item name
    # separately, e.g. a legacy array with an "指标" column inside the "指标" cell.
    while name in parents:
        name = "明细·" + name
    return name


# Reconcile only unambiguous variants within this particular subtable. Never
# conflate names of tests (cell values), or collapse two columns in one report.
_COLUMN_EQUIVALENTS = (
    ("检验项目", "检测项目", "项目名称", "指标名称", "检查项目"),
    ("检验结果", "检测结果", "测定值", "测量值", "检测数值", "实测值"),
    ("参考范围", "参考区间", "参考值范围"),
    ("单位", "计量单位", "检测单位"),
    ("test name", "analyte name"), ("reference range", "reference interval"),
    ("measured value", "test result"), ("unit", "units"),
)


def _column_mapping(keys, incoming):
    # Always prefer the precise name when multiple valid variants already exist.
    mapping = {}
    for group in _COLUMN_EQUIVALENTS:
        previous = [k for k in keys if k.casefold() in group]
        current = [k for k in incoming if k.casefold() in group]
        if len(previous) == len(current) == 1:
            mapping[current[0]] = previous[0]
    return mapping


def _detail_rows(value, field, parents):
    keys = [c["label"] for c in field["fields"]]
    if not automatic(field):
        aliases = {c["caption"]: c["label"] for c in field["fields"] if "caption" in c}
        if aliases:
            value = [{aliases.get(k, k): v for k, v in row.items()} for row in _entries(value, keys + list(aliases))]
        return _checked_entries(value, keys)
    rows = _entries(value, keys)
    # Never turn a broken legacy cell into a partial table. Keep its raw value for review.
    incoming = {key: _child_name(key, parents) for row in rows for key in row}
    mapping = _column_mapping(keys, set(incoming.values())) if keys else {}
    known = {k.casefold(): k for k in keys}
    result = []
    for row in rows:
        cleaned = {}
        for key, val in row.items():
            name = incoming[key]
            name = mapping.get(name, name)
            if name not in keys:
                name = known.setdefault(name.casefold(), name)
            if name in cleaned or isinstance(val, (list, dict)):
                raise ValueError("明细列名无效，请检查明细内容。")
            cleaned[name] = val
        result.append(cleaned)
    return result


def normalize_detail(value, field, parents=(), *, extracted=False):
    try:
        rows = _detail_rows(value, field, parents)
        if extracted and not automatic(field):
            keys = [c["label"] for c in field["fields"]]
            rows = [{key: row.get(key) for key in keys} for row in rows]
        return json.dumps(rows, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError) as error:
        raise ValueError(f"「{field['label']}」明细格式无效，请检查列名和 JSON 数组。") from error


def display_detail(value, field, *, all_columns=False):
    """A single-record popup can omit unused columns. A combined export needs a fixed schema."""
    keys = [c["label"] for c in field["fields"]]
    try:
        rows = _checked_entries(value, keys)
        if rows and automatic(field) and not all_columns:
            present = {key for row in rows for key in row}
            keys = [k for k in keys if k in present]
        headers = keys if automatic(field) else column_names(field)
        return {"columns": headers, "rows": [[r.get(k) for k in keys] for r in rows], "count": len(rows)}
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


def learn_columns(field, rows):
    """Extend a local schema from flat AI results. Never include cell values in the next prompt."""
    if not automatic(field):
        return
    columns = {c["label"]: c for c in field["fields"]}
    for row in rows:
        for key, value in row.items():
            col = columns.get(key)
            if col is None:
                col = columns[key] = {"label": key, "type": "text"}
                field["fields"].append(col)
            if col["type"] == "text" and value not in (None, ""):
                # A result column can include numbers alongside '<0.1' or qualitative readings.
                col["type"] = _kind(value)


def prepare_details(fields, values, *, learn_labels=None):
    """Normalize an incoming row in place and return the schema to publish before its SQL insert/update."""
    if not any(f["label"] in values for f in specs(fields)):
        return fields
    fields = deepcopy(fields)
    parents = {f["label"] for f in fields}
    for f in specs(fields):
        label = f["label"]
        if learn_labels is not None and label not in learn_labels:
            continue
        if values.get(label) in (None, ""):
            continue
        try:
            normalized = normalize_detail(values[label], f, parents)
        except ValueError:
            # Keep malformed source values intact without blocking unrelated cells.
            continue
        values[label] = normalized
        if automatic(f):
            learn_columns(f, json.loads(normalized))
    return fields


def write_approved(tracker, target, values, *, live=None, learn_labels=None, **updates):
    """Publish new columns together with their first approved row, before the SQL projection.

    The caller's conditional update must still own the row. Discovering columns is
    additive and must not invalidate other extractions running on the same schema.
    """
    if not any(automatic(f) for f in specs(tracker.fields)):
        return target.update(values=values, **updates)
    from .models import KbTracker
    with transaction.atomic():
        live = live or KbTracker.objects.select_for_update().get(pk=tracker.pk)
        if live.schema_version != tracker.schema_version:
            return 0
        values = dict(values)
        fields = prepare_details(live.fields, values, learn_labels=learn_labels)
        if fields != live.fields:
            KbTracker.objects.filter(pk=live.pk).update(fields=fields, updated_at=timezone.now())
        count = target.update(values=values, **updates)
        if not count:
            transaction.set_rollback(True)
        return count


@transaction.atomic
def _remap_detail(value, previous, current):
    """Preserve the requested column when adding/removing a colliding parent."""
    before = {c.get("caption", c["label"]): c["label"] for c in previous.get("fields", [])}
    after = {c.get("caption", c["label"]): c["label"] for c in current["fields"]}
    changes = {before[k]: v for k, v in after.items() if k in before and before[k] != v}
    if not changes:
        return value
    rows = _entries(value, list(before.values()))
    for row in rows:
        moved = {new: row.pop(old) for old, new in changes.items() if old in row}
        if any(k in row and row[k] != v for k, v in moved.items()):
            raise ValueError("明细列名冲突。")
        row.update(moved)
    return rows


def save_configuration(tracker, fields, instruction, *, eligible_rows=None):
    """Reindex legacy cells without OCR. Invalid historic values stay available for correction."""
    from .models import KbTracker
    from .tracker_items import active_record_rows
    old = tracker.fields
    version = tracker.schema_version
    parents = {f["label"] for f in fields}
    details = specs(fields)
    # Infer all existing keys for a newly enabled field, including infrequent ones.
    # Never learn column names from a disabled document or unconfirmed proposal.
    previous_auto = {f["label"] for f in specs(old) if f.get("auto")}
    new = [f for f in details if f.get("auto") and f["label"] not in previous_auto]
    if new:
        approved = eligible_rows if eligible_rows is not None else active_record_rows(tracker.rows.all())
        samples = approved.filter(status="done").order_by("pk").values_list("values", flat=True)
        for sample in samples.iterator(chunk_size=100):
            for f in new:
                try:
                    rows = _detail_rows(sample.get(f["label"]), f, parents)
                except (ValueError, TypeError, RecursionError):
                    continue
                learn_columns(f, rows)
    changed = old != fields
    tracker.fields, tracker.instruction = fields, instruction
    if changed:
        tracker.schema_version += 1
    # An automatic addition by another worker does not advance schema_version.
    if not KbTracker.objects.filter(pk=tracker.pk, schema_version=version, fields=old).update(
            fields=fields, instruction=instruction, schema_version=tracker.schema_version, updated_at=timezone.now()):
        raise ValueError("追踪表字段已变化，请刷新后重试。")
    if not changed or not (specs(old) or details):
        return 0
    invalid = 0
    previous = {f["label"]: f for f in specs(old)}
    for row in tracker.rows.only("pk", "values", "proposed_values").iterator(chunk_size=100):
        for target in (row.values, row.proposed_values):
            for f in details:
                name = f["label"]
                if name not in target or target[name] in (None, ""):
                    continue
                try:
                    restored = _remap_detail(target[name], previous.get(name, {}), f)
                    target[name] = normalize_detail(restored, f, parents)
                except ValueError:
                    invalid += 1
        # Writing approved values refreshes the projection, including inherited fields.
        tracker.rows.filter(pk=row.pk).update(values=row.values, proposed_values=row.proposed_values)
    return invalid
