"""Paged detail, grouped and cross-tab projections of a designed table."""
import json
from collections import defaultdict
from functools import partial

from django.core.paginator import Paginator
from django.db import connections
from django.db.models import Aggregate, Avg, Case, Count, F, FloatField, Max, Min, Q, Sum, TextField, Value, When
from django.db.models.functions import Cast, NullIf
from django.urls import reverse

from .tracker_query import NUMERIC, TrackerText


def detail_grid(spec, records):
    fields = spec["fields"]
    return {"headers": [{"group": f["group"], "label": f["label"], "sort": f["label"]} for f in fields],
            "rows": [{"cells": [r["values"].get(f["label"]) for f in fields],
                      **{k: r[k] for k in ("source", "url", "quote") if r.get(k)}} for r in records]}


def grouped_grid(view, keys, pivots, values):
    headers = [{"group": "", "label": name, "sort": {"axis": i}} for i, name in enumerate(view["rows"])]
    for column in pivots:
        for i, metric in enumerate(view["measures"]):
            headers.append({"group": str(column if column not in (None, "") else "—") if view["column"] else "",
                            "label": metric["label"], "sort": {"metric": i, "pivot": column}})
    rows = [{"cells": [*key, *(v for column in pivots for v in values.get((key, column), [None]*len(view["measures"])))]}
            for key in keys]
    return {"headers": headers, "rows": rows}


def preview_grid(spec, records):
    view = spec["view"]
    if view["kind"] == "detail":
        return detail_grid(spec, records)
    keys, pivots, groups = {}, {}, defaultdict(list)
    for row in records:
        cells = row["values"]
        key = tuple(cells.get(f) for f in view["rows"])
        col = cells.get(view["column"]) if view["column"] else None
        keys[key] = pivots[col] = None
        groups[key, col].append(cells)
    values = {}
    for k, group in groups.items():
        result = []
        for m in view["measures"]:
            vals = [r.get(m["field"]) for r in group if r.get(m["field"]) not in (None, "")]
            op = m["op"]
            if op == "count":
                result.append(len(group))
            elif not vals:
                result.append(None)
            elif op in ("sum", "avg"):
                try:
                    total = sum(float(v) for v in vals)
                    result.append(total if op == "sum" else total/len(vals))
                except (TypeError, ValueError):
                    result.append(None)
            else:
                result.append(vals[-1] if op == "last" else (min if op == "min" else max)(vals))
        values[k] = result
    return grouped_grid(view, keys, pivots or {None: None}, values)


class LastValue:
    def __init__(self):
        self.stamp = ("", -1)
        self.value = None

    def step(self, value, updated, pk):
        if value not in (None, "") and (updated, pk) > self.stamp:
            self.stamp, self.value = (updated, pk), value

    def finalize(self):
        return self.value


def live_grid(sheet, query, params):
    spec = sheet.definition
    fields = {f["label"]: f["type"] for f in spec["fields"]}
    view = projection_view(params, fields) if params.get("project") else spec["view"]
    qs = query.sheet_data(sheet, [sheet.tracker]).filter(status="done")
    search, field = params.get("q", "").strip(), params.get("field", "")
    if search:
        op = params.get("op") or "contains"
        if field and op not in ("contains", "eq", "gt", "gte", "lte", "lt", "between"):
            raise ValueError("筛选条件无效。")
        kind = fields.get(field) if op != "contains" else "text"
        value = [search, params.get("end", "")] if op == "between" else search
        filters = [{"field":field, "op":op, "value":value, "type":kind if kind in ("number","date") else "text"}] if field else None
        ids = query.lookup(kb_slug=sheet.tracker.kb.slug, sheet_id=sheet.pk, filters=filters,
                           query="" if field else search, _matching_ids=True)
        qs = qs.filter(pk__in=ids)
    use_detail = params.get("detail") == "1" or view["kind"] == "detail"
    page_size = 50
    if use_detail:
        order = params.get("sort", "")
        if order:
            if order not in fields:
                raise ValueError("请选择有效的排序字段。")
            from .table_order import order_cell
            qs = order_cell(qs, order, params.get("desc") == "1", fields[order])
        else:
            qs = qs.order_by("record_title", "pk")
        page = Paginator(qs, page_size).get_page(params.get("page"))
        records = []
        from_docs = spec["source"] == "documents"
        for r in page.object_list.values("pk", "values", "record_title", "report_source", *(["source__document_id", "quote"] if from_docs else ["document_id"])):
            doc_id = r["source__document_id"] if from_docs else r["document_id"]
            url = (reverse("kb:document_html", args=[doc_id]) if doc_id else
                   reverse("kb:tracker", args=[sheet.tracker.kb.slug]) + "?record=" + str(r["pk"]))
            name = r["record_title"]
            if r["report_source"]:
                from .pdf_reports import source_link
                link = source_link(doc_id, r["report_source"])
                name, url = f"{name} · {link['name']}", link["url"]
            records.append({**r, "source": name, "url": url})
        result = detail_grid(spec, records)
        columns = None
    else:
        return projection_grid(qs, fields, view, params)
    return {**result, "page": page.number, "pages": page.paginator.num_pages, "total":page.paginator.count,
            "column_page": columns.number if columns is not None else 1,
            "column_pages": columns.paginator.num_pages if columns is not None else 1}


def projection_view(params, fields):
    """A temporary view can reference only the visible fields supplied by the caller."""
    kind, axis = params.get("project"), params.get("axis")
    column = params.get("across", "") if kind == "pivot" else ""
    metric, op = params.get("metric", ""), params.get("reduce", "count")
    if kind not in ("group", "pivot") or axis not in fields:
        raise ValueError("请选择有效的分组字段。")
    if kind == "pivot" and (column not in fields or column == axis):
        raise ValueError("交叉表的列分组须与行分组不同。")
    if op not in ("count", "last", "sum", "avg", "min", "max") or op != "count" and metric not in fields:
        raise ValueError("指标计算方式无效。")
    if op == "count":
        metric = ""
    elif op in ("sum", "avg") and fields[metric] not in ("number", "auto"):
        raise ValueError("求和与平均值需要数值字段。")
    return {"kind": kind, "rows": [axis], "column": column,
            "measures": [{"field":metric, "op":op, "label":metric or "记录数"}]}


def project_records(rows, fields, params):
    types = {name: "auto" for name in fields}
    view = projection_view(params, types)
    metric = view["measures"][0]
    if metric["op"] in ("sum", "avg"):
        types[metric["field"]] = "number"
    return projection_grid(rows.filter(status="done"), types, view, params)


def projection_grid(qs, fields, view, params):
    page_size = 50
    axes = [f"axis_{i}" for i in range(len(view["rows"]))]
    qs = qs.annotate(**{a: NullIf(TrackerText(f, "values"), Value(""), output_field=TextField())
                        for a, f in zip(axes, view["rows"])})
    dimension = view["column"]
    if dimension:
        qs = qs.annotate(cross_key=NullIf(TrackerText(dimension, "values"), Value(""), output_field=TextField()))
    aggregates = []
    for i, measure in enumerate(view["measures"]):
        field, op = measure["field"], measure["op"]
        val = TrackerText(field, "values")
        if op == "count":
            aggregate = partial(Count, "pk")
        elif op == "last":
            conn = connections[qs.db]
            conn.ensure_connection()
            conn.connection.create_aggregate("tracker_sheet_last", 3, LastValue)
            aggregate = partial(Aggregate, val, "updated_at", "pk", function="tracker_sheet_last", output_field=TextField())
        else:
            if fields[field] == "number":
                alias = f"raw_{i}"
                qs = qs.annotate(**{alias: val})
                val = Case(When(**{alias + "__regex":NUMERIC}, then=Cast(alias, FloatField())),
                           default=Value(None), output_field=FloatField())
            aggregate = partial({"sum": Sum, "avg": Avg, "min": Min, "max": Max}[op], val)
        aggregates.append(aggregate)
    groups = qs.order_by().values(*axes).distinct()
    raw_sort = params.get("header_sort", "")
    order = list(axes)
    if raw_sort:
        if len(raw_sort) > 4000:
            raise ValueError("请选择有效的排序字段。")
        choice = json.loads(raw_sort)
        if not isinstance(choice, dict):
            raise ValueError("请选择有效的排序字段。")
        if set(choice) == {"axis"} and type(choice["axis"]) is int and 0 <= choice["axis"] < len(axes):
            index = choice["axis"]
            sort_key = axes[index]
            if fields.get(view["rows"][index]) == "number":
                groups = groups.annotate(sort_numeric=Case(When(**{sort_key+"__regex":NUMERIC},
                    then=Cast(sort_key, FloatField())), default=Value(None), output_field=FloatField()))
                sort_key = "sort_numeric"
        elif (set(choice) == {"metric","pivot"} and type(choice["metric"]) is int and
              0 <= choice["metric"] < len(aggregates) and (choice["pivot"] is None or isinstance(choice["pivot"], str))
              and (dimension or choice["pivot"] is None)):
            pivot_filter = Q(cross_key=choice["pivot"]) if dimension else None
            expr = aggregates[choice["metric"]](filter=pivot_filter)
            if dimension and view["measures"][choice["metric"]]["op"] == "count":
                expr = NullIf(expr, Value(0))
            groups = qs.order_by().values(*axes).annotate(sort_metric=expr)
            sort_key = "sort_metric"
        else:
            raise ValueError("请选择有效的排序字段。")
        order.insert(0, F(sort_key).desc(nulls_last=True) if params.get("header_desc") == "1" else F(sort_key).asc(nulls_last=True))
    page = Paginator(groups.order_by(*order), page_size).get_page(params.get("page"))
    keys = [tuple(row[a] for a in axes) for row in page.object_list]
    cols, columns = [None], None
    if dimension:
        columns = Paginator(qs.order_by("cross_key").values_list("cross_key", flat=True).distinct(), 7).get_page(params.get("column_page"))
        cols = list(columns.object_list)
        qs = qs.filter(Q(cross_key__in=[v for v in cols if v is not None]) |
                       (Q(cross_key__isnull=True) if None in cols else Q(pk__in=[])))
    selected = Q(pk__in=[])
    for key in keys:
        selected |= Q(**dict(zip(axes, key)))
    reducers = {f"val_{i}": aggregate() for i, aggregate in enumerate(aggregates)}
    grouped = qs.filter(selected).order_by().values(*axes, *(["cross_key"] if dimension else [])).annotate(**reducers)
    values = {(tuple(row[a] for a in axes), row.get("cross_key")): [row[m] for m in reducers] for row in grouped}
    result = grouped_grid(view, keys, cols, values)
    return {**result, "page": page.number, "pages": page.paginator.num_pages, "total":page.paginator.count,
            "column_page": columns.number if columns is not None else 1,
            "column_pages": columns.paginator.num_pages if columns is not None else 1}
