"""Query authorized library documents and file-backed tables without putting their rows into a prompt."""
from uuid import UUID

from django.db.models import Case, F, IntegerField, Min, Q, TextField, Value, When
from django.db.models.functions import Greatest, Length, Lower, StrIndex, Substr

from . import access
from .active_fields import visible_fields
from .models import Document, KbTracker, KnowledgeBase
from .spreadsheet_rows import row_documents_q
from .tracker_items import visible_items
from .tool_arguments import boolean, container, integer, unpack
from .tracker_query import TrackerQuery, encode
from .tracker_reference_config import UNAVAILABLE, source_libraries
from .tracker_sheets import permitted_docs

DETAIL_LIMIT = 20
QUERY_CHARS = 4000


def reference_call(call):
    """Normalize transport shapes only. Source IDs, field names and cell values stay literal."""
    data = unpack(call)
    name = data.pop("name", None)
    if name and data.get("tool") and name != data["tool"]:
        raise ValueError("每次调用只能指定一个工具名称。")
    data.setdefault("tool", name)
    for key in ("limit", "offset", "field_offset", "sheet_offset"):
        if key in data:
            data[key] = integer(data[key])
    if "schema_only" in data:
        data["schema_only"] = boolean(data["schema_only"])
        if not isinstance(data["schema_only"], bool):
            raise ValueError("schema_only 只接受 true 或 false。")
    if "pages" in data:
        pages = container(data["pages"])
        data["pages"] = [integer(p) for p in (pages if isinstance(pages, list) else [pages])]
    for key in ("filters", "columns", "metrics", "order_by", "group_by", "updates"):
        if key not in data:
            continue
        values = container(data[key])
        if isinstance(values, dict) and (key != "updates" or "field" in values):
            values = [values]
        if key in ("columns", "group_by") and isinstance(values, str) and values:
            values = [values]
        if key == "group_by" and isinstance(values, list):
            values = [{"field": v} if isinstance(v, str) else v for v in values]
        data[key] = values
    return data


def positive(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"limit 必须在 1 至 {maximum} 之间。")
    return value


def offset(value):
    if type(value) is not int or not 0 <= value <= 1000000:
        raise ValueError("分页位置无效。")
    return value


def term(value, *, required=False):
    if not isinstance(value, str) or len(value) > 160 or (required and not value.strip()):
        raise ValueError("请输入不超过 160 字的具体查询词。")
    return value.strip()


def excerpt(doc, call, size=2400):
    query, start = term(call.get("query", "")), call.get("offset",0)
    if type(start) is not int or not 0 <= start < 2**31:
        raise ValueError("文档读取位置无效。")
    if doc.is_spreadsheet and doc.uses_spreadsheet_rows:
        raise ValueError("这份文件按行入库，请使用 query_tracker 筛选或汇总。")
    if doc.is_spreadsheet and not query:
        raise ValueError("请用 query_tracker 查询文档中已识别的表格，或按关键词读取正文。")
    docs = Document.objects.filter(pk=doc.pk, status=Document.Status.COMPLETED).annotate(length=Length("md_content"))
    if query:
        docs = docs.annotate(pos=StrIndex(Lower("md_content"),Lower(Value(query))))
        first = Greatest(Value(1), F("pos")-min(400,size//4))
    else:
        docs = docs.annotate(pos=Value(1))
        first = Value(start+1)
    row = (docs.annotate(first=first).annotate(snippet=Substr("md_content",F("first"),size))
           .values("pos","first","length","snippet").first())
    if row is None:
        raise ValueError(UNAVAILABLE)
    if not row["length"]:
        raise ValueError("参考文档没有可读取的正文，请选择已有 OCR 文本的文件。")
    if not row["pos"] or row["first"] > row["length"]:
        return {"found":False,"length":row["length"]}
    start, snippet, length = row["first"]-1,row["snippet"],row["length"]
    end = start + len(snippet)
    return {"text":snippet,"offset":start,"length":length,"next":end if end<length else None,
            "truncated":start>0 or end<length}


def lookup_args(call):
    args = {k:call[k] for k in ("query","columns","filters","order_by","metrics","group_by","offset") if k in call}
    if "query" in args: args["query"] = term(args["query"])
    limit = positive(call.get("limit",8), DETAIL_LIMIT)
    if args.get("order_by") and (args.get("metrics") or args.get("group_by")):
        raise ValueError("分组汇总按分组字段返回，不能将一页分组当作全量排名。")
    if len(encode(args)) > 3500:
        raise ValueError("查询条件过长，请按当前记录缩小范围。")
    if not any(args.get(k) for k in ("query","filters","metrics","group_by")):
        if not (args.get("columns") and (args.get("order_by") or limit <= 3) and not args.get("offset")):
            raise ValueError("请用 filters 定位记录，或用 metrics 汇总。仅取样时指定 columns 且 limit 不超过 3。")
    return args, limit


def schema_page(fields, sheets=(), *, call=None, budget=950):
    call = call or {}
    phrase = term(call.get("query","")).casefold()
    result = {}
    for name, values, position in (("fields", fields, "field_offset"), ("worksheets", sheets, "sheet_offset")):
        values = [s for s in values if not phrase or phrase in s.casefold()]
        start = offset(call.get(position,0))
        result[name+"_count"] = len(values)
        page = []
        for value in values[start:start+(32 if name=="fields" else 10)]:
            if sum(len(encode(item))+1 for item in page)+len(encode(value)) > budget:
                # Keep long but legitimate labels accessible through a targeted describe_table.
                if not page and call and len(encode(value)) <= 4000: page.append(value)
                break
            page.append(value)
        result[name] = page
        if start+len(page)<len(values):
            result["next_"+position] = start+len(page)
    return result


class DocumentQuery(TrackerQuery):
    """Both archived rows and current design entries must come from the selected document set."""
    def __init__(self, owner, library, members, documents, *, worksheets=False, record_scope=False):
        super().__init__(lambda kb: kb.pk == library.pk and (record_scope or access.kb_accessible(owner,kb)), source_libraries=members)
        self.documents = documents
        self.worksheets = worksheets
        self._headers = None
        self.worksheet = ""

    def _rows(self, tables):
        records = super()._rows(tables)
        ids = self.documents.order_by().values("pk")
        if self.worksheets:
            records = records.filter(document_id__in=ids, source_row__isnull=False)
            return records.filter(source_sheet=self.worksheet) if self.worksheet else records
        return records.filter((Q(document_id__in=ids) & Q(item__isnull=True)) | visible_items(self.documents))

    def sheet_documents(self, sheet):
        return super().sheet_documents(sheet).filter(pk__in=self.documents.order_by().values("pk"))

    def workbook_headers(self, table):
        if self._headers is not None:
            return self._headers
        # Every imported row contains every declared key, including blank cells. Read just keys
        # from one representative row per file/worksheet, never the complete workbook.
        docs = self.documents.order_by().values("pk")
        first = (table.rows.filter(document_id__in=docs, status="done", source_row__isnull=False)
                 .order_by().values("document_id","source_sheet").annotate(first=Min("pk")).values("first"))
        sample = table.rows.filter(pk__in=first).order_by("pk")
        from django.db import connections
        conn = connections[sample.db]
        allowed = set(visible_fields(table.kb,table))
        headers = {}
        if conn.vendor == "sqlite":
            sql, params = sample.values(sheet_name=F("source_sheet"), sheet_cells=F("values")).query.get_compiler(using=sample.db).as_sql()
            with conn.cursor() as cursor:
                cursor.execute(f'SELECT src.sheet_name, j.key FROM ({sql}) src, json_each(src.sheet_cells) j', params)
                for sheet, key in cursor:
                    if key in allowed: headers.setdefault(sheet, {})[key] = None
        else:
            for sheet, cells in sample.values_list("source_sheet","values").iterator():
                headers.setdefault(sheet, {}).update(dict.fromkeys(key for key in cells if key in allowed))
        self._headers = headers
        return headers

    def lookup_fields(self, table):
        if not self.worksheets:
            return super().lookup_fields(table)
        headers = self.workbook_headers(table)
        return (list(headers.get(self.worksheet, ())) if self.worksheet else
                list(dict.fromkeys(f for columns in headers.values() for f in columns)))


class TableSource:
    def __init__(self, query, tracker, sheet=None, *, worksheets=False):
        self.query, self.tracker, self.sheet, self.worksheets = query, tracker, sheet, worksheets

    def describe(self, call=None, *, initial_budget=700):
        worksheet = term((call or {}).get("worksheet",""))
        from .tracker_subtables import available_details
        subtable = term((call or {}).get("subtable",""))
        if subtable:
            if worksheet or self.worksheets:
                raise ValueError("明细子表请使用 dataset=tracker。")
            _, labels, day = self.query.detail_data(self.tracker.kb.slug, subtable)
            info = {"dataset":"tracker", "subtable":subtable, "date_field":day, **schema_page(labels, call=call)}
            spec = next(f for f in available_details(self.tracker) if f["label"] == subtable)
            return self.with_types(info, [*self.tracker.fields, *spec["fields"]])
        if worksheet and not self.worksheets:
            raise ValueError("只有按行入库的工作簿支持 worksheet。")
        if self.worksheets:
            headers = self.query.workbook_headers(self.tracker)
            if worksheet and worksheet not in headers:
                raise ValueError("工作表不在所选文件范围内。")
            fields = list(headers[worksheet]) if worksheet else list(dict.fromkeys(f for cols in headers.values() for f in cols))
            sheets = sorted(headers)
        else:
            fields = ([f["label"] for f in self.sheet.definition["fields"]] if self.sheet else self.query.lookup_fields(self.tracker))
            sheets = ()
        info = {"dataset":"worksheets" if self.worksheets else "tracker",
                **schema_page(fields,sheets,call=call,budget=1400 if call else initial_budget)}
        if not self.worksheets and (tables := available_details(self.tracker)):
            info["subtables"] = [f["label"] for f in tables]
        return info if self.worksheets else self.with_types(
            info, self.sheet.definition["fields"] if self.sheet else self.tracker.fields)

    @staticmethod
    def with_types(info, fields):
        visible = set(info["fields"])
        types = {f["label"]: f["type"] for f in fields
                 if f["label"] in visible and f.get("type") in ("text", "number", "date")}
        if types:
            info["field_types"] = types
        return info

    def lookup(self, call):
        worksheet = term(call.get("worksheet",""))
        if worksheet and (not self.worksheets or worksheet not in self.query.workbook_headers(self.tracker)):
            raise ValueError("工作表不在所选文件范围内。")
        if self.worksheets: self.query.worksheet = worksheet
        args, limit = lookup_args(call)
        if subtable := term(call.get("subtable","")):
            if self.worksheets:
                raise ValueError("明细子表请使用 dataset=tracker。")
            args["subtable"] = subtable
        data = self.query.lookup(kb_slug=self.tracker.kb.slug, sheet_id=self.sheet.pk if self.sheet and not subtable else None,
                                 status="done", limit=limit, cap=QUERY_CHARS, cell_chars=180, **args)
        if (args.get("metrics") or args.get("group_by")) and data.get("all_files_ready") is False:
            raise ValueError("参考追踪表仍有未整理的文件，暂不能用不完整的汇总登记。")
        result = {k:v for k,v in data.items() if k in ("kind","columns","groups","total_groups","total_matched","offset",
                                                        "has_more","next_offset","all_files_ready","notice")}
        if "rows" in data:
            result["rows"] = [{k:v for k,v in r.items() if k in ("source_row","source_sheet","row_id","document_name","values")}
                              for r in data["rows"]]
        dataset = "worksheets" if self.worksheets else "tracker"
        result["dataset"] = dataset
        return result, {**args, "dataset":dataset, "limit":limit, **({"worksheet":worksheet} if worksheet else {})}


class LibrarySource:
    def __init__(self, owner, target, library, *, record_item=None, record_document=None):
        self.owner, self.library = owner, library
        self.record_scope = record_item is not None or record_document is not None
        if self.record_scope:
            if (access.root_kb(target).pk != library.pk or
                (record_item is not None and record_item.tracker.kb_id != target.pk) or
                (record_document is not None and access.root_kb(record_document.kb).pk != library.pk)):
                raise ValueError(UNAVAILABLE)
            self.members = KnowledgeBase.objects.filter(Q(pk=library.pk) | Q(parent_id=library.pk))
            if owner: self.members = self.members.filter(access.kb_q(owner))
            docs = record_item.documents.all() if record_item is not None else Document.objects.filter(pk=record_document.pk)
        else:
            self.members = source_libraries(owner,target,library)
            docs = Document.objects.all()
        self.documents = permitted_docs(docs.filter(kb__in=self.members))
        self._tables = {}

    def has_workbooks(self):
        return self.documents.filter(row_documents_q()).exists()

    def document(self, key):
        try:
            identifier = UUID(key)
        except (ValueError, TypeError, AttributeError):
            raise ValueError(UNAVAILABLE) from None
        doc = self.documents.select_related("kb__parent").defer("md_content","html_content").filter(pk=identifier).first()
        if not doc: raise ValueError(UNAVAILABLE)
        return doc

    def search(self, call, *, mode="auto"):
        q = term(call.get("query",""), required=True)
        start, limit = offset(call.get("offset",0)), positive(call.get("limit",5),8)
        match = Q(original_name__icontains=q) | Q(description__icontains=q)
        # Row-mode sheets store a manifest in md_content. Never search that as document prose.
        candidates = self.documents.exclude(row_documents_q()) if mode == "text" else self.documents
        prose = Q(md_content__icontains=q) | (Q(md_content="") & Q(html_content__icontains=q))
        rows = candidates.filter(match | (~row_documents_q() & prose))
        rows = rows.annotate(rank=Case(When(original_name__icontains=q,then=0),When(description__icontains=q,then=1),
                                      default=2,output_field=IntegerField()),
                             blurb=Substr("description",1,150),
                             rows_mode=Case(When(row_documents_q(),then=Value(1)),default=Value(0)),
                             snippet=Case(When(row_documents_q(),then=Value("")),
                                default=Substr("md_content",Greatest(Value(1),StrIndex(Lower("md_content"),Lower(Value(q)))-60),180),
                                output_field=TextField()))
        columns = ["pk","original_name","blurb","rows_mode"] + ([] if mode == "tables" else ["snippet"])
        hits = list(rows.order_by("rank","original_name","pk").values(*columns)[start:start+limit+1])
        return {"documents":[{"document":str(r["pk"]),"name":r["original_name"],"description":r["blurb"],
                              **({"excerpt":r["snippet"]} if mode != "tables" and not r["rows_mode"] else {}),
                              "access":"query_tracker" if mode == "tables" or r["rows_mode"] else "read_document"} for r in hits[:limit]],
                "next_offset":start+limit if len(hits)>limit else None}

    def table(self, document=None, dataset="auto"):
        if dataset not in ("auto","worksheets","tracker","embedded"):
            raise ValueError("dataset 可选择 worksheets、tracker 或 embedded。")
        key = (document.pk if document else None,dataset)
        if key in self._tables: return self._tables[key]
        if dataset == "embedded":
            return self.embedded(document, key)
        docs = self.documents.filter(pk=document.pk) if document else self.documents
        workbook = document and document.is_spreadsheet and document.uses_spreadsheet_rows
        if dataset == "auto" and document is not None and not workbook:
            original = self.table(document,"embedded")
            if original is not None:
                self._tables[key] = original
                return original
        rows_first = dataset == "worksheets" or (dataset == "auto" and (workbook or (document is None and docs.filter(row_documents_q()).exists())))
        owners = list(dict.fromkeys([self.library.pk, *([document.kb_id] if document else [])]))
        tables = {t.kb_id:t for t in KbTracker.objects.filter(kb_id__in=owners).select_related("kb__parent")}
        for pk in (owners if rows_first else reversed(owners)):
            table = tables.get(pk)
            if table is None or (not table.enabled and not rows_first): continue
            chosen = docs.filter(row_documents_q()) if rows_first else docs
            service = DocumentQuery(self.owner,table.kb,self.members,chosen,worksheets=bool(rows_first),record_scope=self.record_scope)
            if rows_first:
                if table.rows.filter(document__in=chosen,source_row__isnull=False,status="done").exists():
                    found = TableSource(service,table,worksheets=True)
                    self._tables[key] = found
                    return found
            else:
                sheet = service.resolve_sheet(table.kb.slug,tables=[table])
                raw = service._rows([table]).filter(status="done")
                if sheet and sheet.definition["source"]=="documents":
                    if sheet.sources.filter(document__in=chosen).exists():
                        found = TableSource(service,table,sheet)
                        self._tables[key] = found
                        return found
                    sheet = None
                if raw.exists() and (sheet or visible_fields(table.kb,table)):
                    found = TableSource(service,table,sheet)
                    self._tables[key] = found
                    return found
        if dataset == "auto" and document is None and rows_first:
            return self.table(dataset="tracker")
        self._tables[key] = None
        return None

    def embedded(self, document, key):
        from .tracker_reference_originals import OriginalTableSource
        if not document or (document.is_spreadsheet and document.uses_spreadsheet_rows):
            return None
        source = OriginalTableSource(document)
        self._tables[key] = source if source.menu else None
        return self._tables[key]
