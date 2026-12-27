"""Source choices and read-only field discovery for cross-library Digest."""

from collections import defaultdict
from itertools import combinations, islice
import re
import unicodedata

from .tool_arguments import boolean, integer


def resolve(sources, key):
    matches = [s for s in sources if key == s.get("id")]
    if not matches:
        matches = [s for s in sources if key == s["name"]]
    if not isinstance(key, str) or len(matches) != 1:
        raise ValueError("请用 sources 中唯一的 id 指定已选择的来源库。")
    return matches[0]


def paths(source):
    return [
        f"{table}.{column}" for table, columns in source.get("subtables", {}).items() for column in columns
    ]


def normalize_rules(raw, sources, totals_only=False):
    """Bind optional settings to actual selected library IDs, never to their order."""
    if not isinstance(raw, dict):
        raise ValueError("source_rules 应为按来源 id 分组的对象。")
    rules = {}
    for key, data in raw.items():
        source = resolve(sources, key)
        if source["id"] in rules or not isinstance(data, dict):
            raise ValueError("每个来源库只能指定一组 source_rules。")
        prefix = source["name"]
        rule = {}
        unknown = data.keys() - {
            "columns",
            "join_key",
            "driver",
            "batch_by_key",
            "filters",
            "window",
            "days",
            "date_field",
        }
        if unknown:
            raise ValueError(f"{prefix} 的 source_rules 不支持 {sorted(unknown)[0][:80]}。")
        if "days" in data:
            days = integer(data["days"])
            if type(days) is not int or not 1 <= days <= 366:
                raise ValueError(f"{prefix} 的 days 应为 1 至 366 的整数。")
            rule["days"] = days
        window = data.get("window") or ("date" if data.get("date_field") else "")
        if window:
            if window not in ("added", "updated", "date", "all"):
                raise ValueError(f"{prefix} 的 window 应为 added、updated、date 或 all。")
            rule["window"] = window
        for flag in ("driver", "batch_by_key"):
            val = boolean(data.get(flag, False))
            if type(val) is not bool:
                raise ValueError(f"{prefix} 的 {flag} 应为 true 或 false。")
            if val:
                rule[flag] = True
        fields = source.get("fields", [])
        scalars = set(fields) - source.get("subtables", {}).keys()
        for key in ("join_key", "date_field"):
            label = data.get(key)
            if label or (key == "date_field" and window == "date"):
                if not isinstance(label, str) or label not in scalars:
                    raise ValueError(f"{prefix} 的 {key} 需要一个可见的主表普通字段。")
                rule[key] = label
        if "date_field" in rule and window != "date":
            raise ValueError(f"{prefix} 使用 date_field 时请选择 window=date。")
        filters = data.get("filters", {})
        if not isinstance(filters, dict) or any(
            k not in scalars or type(v) not in (str, float, int, bool) for k, v in filters.items()
        ):
            raise ValueError(f"{prefix} 的 filters 需要按主表字段名填写等值条件。")
        if filters:
            rule["filters"] = filters
        columns = data.get("columns")
        if columns is not None:
            if not isinstance(columns, list) or not columns or not all(isinstance(k, str) for k in columns):
                raise ValueError(f"{prefix} 的 columns 需要列名数组，读取全部列时请省略 columns。")
            available = set(fields) | set(paths(source))
            for name in columns:
                if name not in available:
                    raise ValueError(
                        f"来源「{prefix}」的列「{name[:80]}」不可用，请用 read_source_fields 核对。"
                    )
            rule["columns"] = list(dict.fromkeys(columns))
        if rule.get("batch_by_key") and not rule.get("driver"):
            raise ValueError("batch_by_key 只能设置在驱动表上。")
        if source["source"] == "documents" and (
            window not in ("", "added", "all") or (rule and source.get("pinned_documents"))
        ):
            raise ValueError("文档库只能选择新增或全量，固定文档不需要设置日期范围。")
        if rule:
            rules[source["id"]] = rule
    drivers = [r for r in rules.values() if r.get("driver")]
    keyed = sum(bool(r.get("join_key")) for r in rules.values())
    if drivers or keyed:
        if len(drivers) != 1 or not drivers[0].get("join_key") or keyed < 2 or totals_only:
            raise ValueError("关联需要明细模式、一个 driver 主来源和至少两库的 join_key。")
        if drivers[0].get("batch_by_key") and keyed != len(sources):
            raise ValueError("按键分批需每个来源都指定 join_key。")
    return rules


def page_number(request):
    page = integer(request.get("page", 1))
    if type(page) is not int or not 1 <= page <= 100000:
        raise ValueError("page 需要从 1 开始的整数。")
    return page


def field_page(source, request):
    labels = source.get("fields", []) + paths(source)
    term = request.get("query", "")
    if not isinstance(term, str):
        raise ValueError("query 应为列名关键词。")
    selected = [k for k in labels if term.casefold() in k.casefold()]
    page = page_number(request)
    start = (page - 1) * 80
    return {
        "id": source["id"],
        "fields": selected[start : start + 80],
        "total": len(selected),
        "next_page": page + 1 if start + 80 < len(selected) else None,
    }


def compact_sources(sources):
    # The full schemas stay server-side for comparisons and lookup, even on wide worksheets.
    result = []
    for source in sources:
        item = dict(source)
        if "fields" in source:
            item["fields"] = source["fields"][:80]
            if "subtables" in source:
                item["subtables"] = {k: v[:40] for k, v in source["subtables"].items() if k in item["fields"]}
            item["field_count"] = len(source["fields"]) + len(paths(source))
            item["has_more_fields"] = len(item["fields"]) + len(paths(item)) < item["field_count"]
        result.append(item)
    return result


def compare(sources, request):
    trackers = [s for s in sources if s["source"] == "tracker"]
    # Include subtable paths, but never suggest matching an entire subtable as a scalar.
    groups = defaultdict(lambda: defaultdict(list))
    shared = None
    for source in trackers:
        fields = set(source["fields"]) - source.get("subtables", {}).keys()
        shared = fields if shared is None else shared & fields
        for parent, labels in [("", sorted(fields)), *source.get("subtables", {}).items()]:
            for label in labels:
                key = re.sub(r"[\s_-]+", "", unicodedata.normalize("NFKC", label).casefold())
                if key:
                    groups[key][source["id"]].append(f"{parent}.{label}" if parent else label)

    def candidates():
        for by_source in groups.values():
            for left, right in combinations(by_source, 2):
                for a in by_source[left]:
                    for b in by_source[right]:
                        yield {"left": left, "left_field": a, "right": right, "right_field": b}

    page = page_number(request)
    start = (page - 1) * 40
    pairs = list(islice(candidates(), start, start + 41))
    return {
        "shared_fields": sorted(shared or [])[:80] if len(trackers) > 1 else [],
        "shared_count": len(shared or []) if len(trackers) > 1 else 0,
        "candidates": pairs[:40],
        "next_page": page + 1 if len(pairs) > 40 else None,
    }
