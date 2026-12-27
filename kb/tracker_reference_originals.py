"""Run bounded reference lookups on actual OCR/Markdown/HTML tables inside one permitted document."""
from datetime import date
from decimal import Decimal, InvalidOperation

from .original_documents import selected_table, table_menu
from .tracker_query import cell, encode, filter_type
from .tracker_reference_queries import QUERY_CHARS, lookup_args, offset, schema_page, term


def typed(value, kind):
    if value in ("", None):
        return None
    if kind == "text":
        return str(value)
    if kind == "date":
        try:
            return date.fromisoformat(str(value).strip()[:10]).isoformat()
        except ValueError:
            return None
    if kind != "number":
        raise ValueError("字段比较类型仅支持 text、number 或 date。")
    try:
        number = Decimal(str(value).strip().replace(",", ""))
        return number if number.is_finite() and abs(number.adjusted()) < 300 else None
    except (ValueError, InvalidOperation):
        return None


class OriginalTableSource:
    def __init__(self, document):
        self.document = document
        self.menu = table_menu(document)

    def choose(self, call):
        key = call.get("table")
        if key is None and len(self.menu) == 1:
            key = self.menu[0]["key"]
        if not isinstance(key,str) or not any(t["key"] == key for t in self.menu):
            raise ValueError("请先查看此文档的表格名称，再用 table 指定其中一张。")
        table = selected_table(self.document,key)
        if not table or table.rows is None:
            raise ValueError("原表不可用，请重新查询工作表。")
        return key, table

    def describe(self, call):
        if len(self.menu) == 1 or call.get("table") is not None:
            key,t = self.choose(call)
            return {"table":key, "title":t.title[:160], **schema_page(t.fields,call=call)}
        start, query = offset(call.get("sheet_offset",0)), term(call.get("query","")).casefold()
        hits = [t for t in self.menu if query in t["title"].casefold() or query in t["key"]]
        return {"tables":[{"table":t["key"],"title":t["title"][:160],"number":t["number"]} for t in hits[start:start+8]],
                "total_tables":len(hits),"next_sheet_offset":start+8 if start+8<len(hits) else None}

    def lookup(self, call):
        key, table = self.choose(call)
        args, limit = lookup_args(call)
        start = offset(args.get("offset",0))
        if call.get("worksheet"): raise ValueError("文档内的表格请使用 table 选择。")
        def rules(key, maximum):
            value = args.get(key,[])
            if not isinstance(value,list) or len(value)>maximum or any(not isinstance(r,dict) for r in value):
                raise ValueError(f"{key} 格式或数量无效。")
            return value
        positions = {f:i for i,f in enumerate(table.fields)}
        def column(field):
            if not isinstance(field,str) or field not in positions:
                raise ValueError("请使用表头中的实际字段名。")
            return positions[field]
        def getter(rule, *, numeric=False):
            idx = column(rule.get("field"))
            kind = "number" if numeric else rule.get("type","text")
            if kind not in ("text","number","date"): raise ValueError("字段类型无效。")
            return lambda row: typed(row[idx] if idx < len(row) else None, kind)
        selected = args.get("columns", table.fields[:6])
        if not isinstance(selected,list) or not 1<=len(selected)<=12:
            raise ValueError("columns 请选择 1 至 12 个实际字段。")
        for f in selected: column(f)
        filters = []
        for r in rules("filters",12):
            op, value, kind = r.get("op","eq"), r.get("value"), filter_type(r)
            read = getter({**r, "type":kind})
            if op == "is_empty" and type(value) is bool:
                filters.append(lambda row,fn=read,v=value: (fn(row) is None) == v)
                continue
            if op not in ("eq","ne","contains","in","between","gt","gte","lt","lte"):
                raise ValueError("筛选条件的操作无效。")
            if op == "contains" and kind != "text": raise ValueError("contains 仅适用于文本字段。")
            if op in ("in","between"):
                if not isinstance(value,list) or not 1<=len(value)<=50 or op=="between" and len(value)!=2:
                    raise ValueError("in 或 between 的取值范围无效。")
                values = [typed(v,kind) for v in value]
            else:
                if isinstance(value,(dict,list)): raise ValueError("筛选值无效。")
                values = [typed(value,kind)]
            if None in values: raise ValueError("筛选值无效，请检查数字、日期或空值条件。")
            def match(row,fn=read,op=op,vs=values):
                x = fn(row)
                if x is None: return False
                first = vs[0]
                if op=="in": return x in vs
                if op=="between": return first <= x <= vs[1]
                if op=="contains": return first.casefold() in x.casefold()
                if op=="eq": return x==first
                if op=="ne": return x!=first
                if op=="gt": return x>first
                if op=="gte": return x>=first
                if op=="lt": return x<first
                return x<=first
            filters.append(match)
        needle = term(args.get("query","")).casefold()
        rows = [(i,r) for i,r in enumerate(table.rows,1) if all(f(r) for f in filters) and
                (not needle or any(needle in str(v).casefold() for v in r))]
        output = {"table":key,"total_matched":len(rows),"offset":start}
        metrics, groups = rules("metrics",6), rules("group_by",3)
        if groups or metrics:
            groupspec = []
            for g in groups:
                field, period = g.get("field"), g.get("period","value")
                if period not in ("value","day","month","year") or any(f==field for f,_,_ in groupspec):
                    raise ValueError("分组字段或日期区间无效。")
                groupspec.append((field,column(field),period))
            grouped = {} if groupspec else {():[]}
            for _,row in rows:
                keys = []
                for _,i,period in groupspec:
                    v = row[i] if i<len(row) else None
                    if period != "value":
                        stamp = typed(v,"date")
                        v = stamp[:{"day":10,"month":7,"year":4}[period]] if stamp else None
                    keys.append(v)
                grouped.setdefault(tuple(keys),[]).append(row)
            specs = []
            for m in metrics or [{"op":"count"}]:
                op = m.get("op")
                name = m.get("as",op)
                if op not in ("count","distinct_count","sum","avg","min","max") or not isinstance(name,str) or not 1<=len(name)<=80 or any(s[1]==name for s in specs):
                    raise ValueError("汇总指标或指标名无效。")
                if op=="count" and m.get("field"): raise ValueError("count 统计行数，无需指定字段。")
                specs.append((op,name,None if op=="count" else getter(m,numeric=op!="distinct_count")))
            def summary(keys):
                values, valid = {}, {}
                for op,name,fn in specs:
                    bucket = grouped[keys]
                    if op=="count": values[name] = len(bucket)
                    elif op=="distinct_count": values[name] = len({v for r in bucket if (v:=fn(r)) is not None})
                    else:
                        nums = [v for r in bucket if (v:=fn(r)) is not None]
                        valid[name] = len(nums)
                        value = (min(nums) if op=="min" else max(nums) if op=="max" else sum(nums)/len(nums) if op=="avg" else sum(nums)) if nums else None
                        values[name] = None if value is None else int(value) if value == value.to_integral() else float(value)
                return {"by":{f:cell(v,180) for (f,_,_),v in zip(groupspec,keys)},"metrics":values,"valid_numeric_values":valid}
            ordered = sorted(grouped,key=lambda ks: tuple((v is None,str(v)) for v in ks))
            count, name = len(ordered), "groups"
            candidates = (summary(k) for k in ordered[start:start+limit])
            output.update(kind="tracker_summary",total_groups=count)
        else:
            order = rules("order_by",3)
            for rule in reversed(order):
                direction, get = rule.get("direction","asc"), getter(rule)
                if direction not in ("asc","desc"): raise ValueError("排序方向无效。")
                ready = [(n,r) for n,r in rows if get(r) is not None]
                ready.sort(key=lambda pair:get(pair[1]),reverse=direction=="desc")
                rows = ready + [(n,r) for n,r in rows if get(r) is None]
            count, name = len(rows), "rows"
            candidates = ({"source_row":n,"values":{f:cell(row[positions[f]] if positions[f]<len(row) else None,180)
                          for f in selected}} for n,row in rows[start:start+limit])
            output.update(kind="tracker_rows",columns=selected)
        output[name] = []
        for item in candidates:
            if len(encode({**output,name:[*output[name],item]})) > QUERY_CHARS-130:
                if not output[name]: raise ValueError("结果过长，请缩小列或分组。")
                break
            output[name].append(item)
        end = start+len(output[name])
        output.update(has_more=end<count,next_offset=end if end<count else None)
        return output, {**args,"dataset":"embedded","table":key,"limit":limit}
