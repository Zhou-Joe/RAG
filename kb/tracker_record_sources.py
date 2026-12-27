"""Allowed retrieval pools for one tracker record. All user/model identifiers are resolved inside a pool."""
from dataclasses import dataclass, field
import json

from django.db.models import Count, Max, Q
from django.utils import timezone

from . import access
from .models import Document, TrackerRow
from .personal_services import load_routes, snapshot
from .tracker_query import TrackerQuery
from .tracker_reference_config import UNAVAILABLE, assert_current, source_libraries
from .tracker_reference_queries import LibrarySource, TableSource
from .tracker_record_search import identifier


class NoTable(ValueError):
    """The authorized, completed document has no queryable table in any dataset."""


class TablePending(ValueError):
    """An authorized source has an active import. Recheck the data, not the model."""


@dataclass
class Scope:
    name: str
    mode: str
    pool: LibrarySource | None = None
    table: TableSource | None = None
    doc: Document | None = None
    note: str = ""
    priority: bool = False
    consulted: dict = field(default_factory=dict)
    table_state: tuple | None = None

    def documents(self, document=None):
        if self.pool is None:
            raise ValueError("此来源仅支持查询追踪表。")
        qs = self.pool.documents
        if self.doc is not None:
            qs = qs.filter(pk=self.doc.pk)
        if document is None:
            return qs
        if not isinstance(document, str) or not document.strip():
            raise ValueError("document 需要是文件名或文件 ID。")
        try:
            pk = identifier(document)
        except ValueError:
            # Exact names are resolved only within this authorized source.
            return qs.filter(original_name=document)
        return qs.filter(Q(pk=pk) | Q(original_name=document))

    def one(self, document=None, *, file_type=None):
        qs = self.documents(document)
        if file_type:
            qs = qs.filter(file_type=file_type).exclude(file="")
        matches = list(qs.select_related("kb__parent").defer("md_content","html_content")
                       .order_by("original_name","pk")[:3])
        if not matches:
            raise ValueError(UNAVAILABLE)
        if len(matches) != 1:
            options = ", ".join(f"{d.original_name} ({d.pk})" for d in matches)
            raise ValueError(f"请在 document 指定一份文件的名称或 ID，例如 {options}。")
        found = matches[0]
        if self.consulted.get(str(found.pk),found.updated_at)!=found.updated_at: raise ValueError(UNAVAILABLE)
        self.consulted[str(found.pk)] = found.updated_at
        return found

    def track(self, ids):
        ids = set(ids)
        if ids:
            revisions = {str(pk):rev for pk,rev in self.documents().filter(pk__in=ids).values_list("pk","updated_at")}
            if set(revisions)!=ids or any(self.consulted.get(k,v)!=v for k,v in revisions.items()):
                raise ValueError(UNAVAILABLE)
            self.consulted.update(revisions)

    def table_visibility(self):
        # A computed total depends on all eligible inputs, not just on rows present in its small result.
        members = self.pool.members if self.pool else self.table.query.source_libraries
        policies = tuple((str(pk),str(fields)) for pk,fields in members.order_by("pk").values_list("pk","active_fields"))
        docs = self.documents() if self.pool else Document.objects.filter(kb__in=members,status="completed")
        counts = docs.order_by().aggregate(n=Count("pk"),last=Max("updated_at"))
        return policies,counts["n"],counts["last"]

    def table_for(self, call, *, local):
        if self.mode=="text": raise ValueError("此来源设置为只检索正文。")
        if self.table_state is None: self.table_state = self.table_visibility()
        if self.table is not None:
            if call.get("document"): raise ValueError("该来源是整张已选追踪表。")
            return self.table
        doc = self.one(call.get("document")) if self.doc is not None or call.get("document") else None
        dataset = call.get("dataset","auto")
        if local:
            if dataset=="tracker": raise ValueError("不能用正在填写的追踪表推断本行数据。")
            if dataset=="auto":
                dataset = "worksheets" if doc is None or (doc.is_spreadsheet and doc.uses_spreadsheet_rows) else "embedded"
        table = self.pool.table(doc,dataset)
        if not table:
            if not local and doc is not None and not self.pool.table(doc, "auto"):
                if (doc.tracker_rows.filter(status__in=("pending", "running")).exists() or
                        doc.designed_sources.filter(status__in=("pending", "running")).exists()):
                    raise TablePending("参考文档的表格尚未就绪，请在表格处理完成后重试。")
                if (doc.uses_spreadsheet_rows or doc.tracker_rows.filter(status="failed").exists() or
                        doc.designed_sources.exclude(status="ready").exists()):
                    raise ValueError("参考文档的表格尚未就绪，请在表格处理完成后重试。")
                raise NoTable("该文档没有可查询的表格。")
            if not local and doc is None and not self.documents().exists():
                raise NoTable("该来源没有可查询的文档。")
            raise ValueError("未找到所选表格，请使用 dataset=auto 并指定文件名或文件 ID，或用 dataset=embedded 查看文件列表。")
        return table


class RecordSources:
    def __init__(self, tracker, row, doc, *, started=None, keep_alive=None):
        self.cutoff = timezone.now()
        self.beaten = self.cutoff   # When the research last showed that it is alive
        self.doc = doc
        self.tracker, resolved = assert_current(tracker,include_sources=True)
        self.schema = tracker.schema_version
        self.row, self.started = row, started
        self.keep_alive = keep_alive   # Tells the extraction the research is alive; None leaves the row alone
        self.config = self.tracker.reference_config or {}
        self.routes = load_routes(self.tracker.reference_user_id) if self.config else snapshot()
        self.owner, target = self.tracker.reference_user, self.tracker.kb
        if row is not None and row.tracker_id != tracker.pk:
            raise ValueError(UNAVAILABLE)
        self.item = row.item if row is not None and row.item_id else None
        if doc is None:
            # The saved collection snapshot is supplied as the record anchor. Never
            # give a document-less record access to other files in this library.
            if (row is None or not row.feed_id or row.feed.kb_id != target.pk
                    or row.document_id or row.item_id or row.source_row is not None):
                raise ValueError(UNAVAILABLE)
            self.members, self.scopes = {}, {}
        else:
            if row is not None and not self.item and row.document_id != doc.pk: raise ValueError(UNAVAILABLE)
            if self.item is not None and self.item.pk != doc.tracker_item_id: raise ValueError(UNAVAILABLE)
            pool = LibrarySource(self.owner,target,access.root_kb(target),record_item=self.item,
                                 record_document=None if self.item else doc)
            expected = self.item.documents.all() if self.item else Document.objects.filter(pk=doc.pk)
            self.members = dict(expected.values_list("pk","updated_at"))
            if not self.members or self.members!=dict(pool.documents.values_list("pk","updated_at")):
                raise ValueError(UNAVAILABLE)
            # Keep the SQL scope exact even if the record gains a member while the model is working.
            pool.documents = pool.documents.filter(pk__in=self.members)
            self.scopes = {"R":Scope("本条记录的附件","auto",pool,doc=None if self.item else doc)}
        self.required = set(self.scopes)
        documents, tables, libraries = resolved

        def register(key, kind, pk, scope):
            ident = f"{kind}:{pk}"
            scope.note = self.config.get("source_notes",{}).get(ident,"")
            self.scopes[key] = scope
            if ident not in self.config.get("optional_sources",[]): self.required.add(key)

        for i,item in enumerate(documents,1):
            mode = "tables" if (str(item.pk) in self.config.get("table_documents",[]) or
                                item.is_spreadsheet and item.uses_spreadsheet_rows) else "auto"
            pool = LibrarySource(self.owner,target,access.root_kb(item.kb))
            register(f"D{i}","document",item.pk,Scope(item.original_name,mode,pool,doc=item,
                     priority=str(item.pk) in self.config.get("direct_documents",[])))
        for i,lib in enumerate(libraries,1):
            mode = self.config.get("library_modes",{}).get(str(lib.pk),"auto")
            pool = LibrarySource(self.owner, target, lib)
            pool.documents = pool.documents.filter(created_at__lte=self.cutoff)
            register(f"L{i}","library",lib.pk,Scope(lib.name,mode,pool))
        for i,table in enumerate(tables,1):
            lib = table.kb
            members = source_libraries(self.owner,target,lib).exclude(
                ~Q(pk=lib.pk) & (Q(category="business")|Q(table_query=True)) & Q(active_fields__isnull=False))
            service = TrackerQuery(lambda k, pk=lib.pk:k.pk==pk and access.kb_accessible(self.owner,k),source_libraries=members)
            register(f"T{i}","tracker",lib.pk,Scope(lib.name,"tracker",
                     table=TableSource(service,table,service.resolve_sheet(lib.slug,tables=[table]))))

    def catalog(self):
        return {k:{"name":s.name,"mode":s.mode,**({"use":s.note} if s.note else {}),
                   **({"priority":True} if s.priority else {}),
                   **({"files":len(self.members)} if k=="R" else {})} for k,s in self.scopes.items()}

    def validate_call(self, call):
        """Offer a repair using registered handles only. Never resolve an untrusted name in the database."""
        key = call.get("source")
        scope = self.scopes.get(key) if isinstance(key, str) else None

        def example(handle):
            args = {k:v for k,v in call.items() if k not in ("tool","source","document")}
            return json.dumps({"tool":call["tool"], "source":handle, **args}, ensure_ascii=False)

        if scope is None:
            matches = [k for k,s in self.scopes.items() if s.doc is not None and s.doc.original_name == key]
            if len(matches) == 1:
                raise ValueError("source 填登记来源编号，文件名不能作为来源。请调用 " + example(matches[0]))
            if matches:
                raise ValueError("多个登记来源使用此文件名，请按任务选择来源编号。示例 " +
                                 " 或 ".join(example(k) for k in matches[:2]))
            raise ValueError("来源不在本条记录的允许范围。source 请从任务的 sources 选择：" + "、".join(self.scopes)
                             + "。")
        chosen = call.get("document")
        if chosen is None: return
        if scope.table is not None:
            raise ValueError(f"{key} 已指定整张追踪表，请省略 document。正确调用示例 " + example(key))
        if scope.doc is not None and chosen not in (str(scope.doc.pk), scope.doc.original_name):
            raise ValueError(f"{key} 已指定一份文件，请省略 document。正确调用示例 " + example(key))

    def check(self):
        live,resolved = assert_current(self.tracker,include_sources=True)
        owner,target = live.reference_user,live.kb
        if self.config:
            if self.doc is not None:
                local = LibrarySource(owner,target,access.root_kb(target),record_item=self.item,
                                      record_document=None if self.item else self.doc)
                local.documents = local.documents.filter(pk__in=self.members)
                self.scopes["R"].pool = local
            docs,tables,libs = resolved
            for i,item in enumerate(docs,1):
                s = self.scopes[f"D{i}"]
                s.doc = item
                s.pool = LibrarySource(owner,target,access.root_kb(item.kb))
            for i,lib in enumerate(libs,1):
                s = self.scopes[f"L{i}"]
                s.pool = LibrarySource(owner,target,lib)
                s.pool.documents = s.pool.documents.filter(created_at__lte=self.cutoff)
            for i,table in enumerate(tables,1):
                s = self.scopes[f"T{i}"]
                old = s.table.tracker
                if old.schema_version!=table.schema_version or old.kb.active_fields!=table.kb.active_fields:
                    raise ValueError(UNAVAILABLE)
                s.table.query.source_libraries = source_libraries(owner,target,table.kb).exclude(
                    ~Q(pk=table.kb_id) & (Q(category="business")|Q(table_query=True)) & Q(active_fields__isnull=False))
        if live.schema_version!=self.schema or live.instruction != self.tracker.instruction:
            raise ValueError("追踪表字段或抽取要求已更改，请重新登记。")
        if self.started and not TrackerRow.objects.filter(pk=self.row.pk,status="running",updated_at=self.started).exists():
            raise ValueError("记录已更新，请重新登记。")
        if self.item and self.members!=dict(self.item.documents.values_list("pk","updated_at")):
            raise ValueError("这条记录的附件已更改，请重新登记。")
        if self.doc is not None and self.members!=dict(self.scopes["R"].documents().values_list("pk","updated_at")):
            raise ValueError(UNAVAILABLE)
        if self.doc is None:
            snapshot = TrackerRow.objects.filter(pk=self.row.pk, tracker=live, feed__kb=target, values=self.row.values,
                                                 status="done", feed_extraction__status="running")
            if target.active_fields != self.tracker.kb.active_fields or not snapshot.exists():
                raise ValueError(UNAVAILABLE)
        for key,scope in self.scopes.items():
            if key!="R" and scope.consulted:
                scope.track(scope.consulted)
            if scope.table_state is not None and scope.table_visibility()!=scope.table_state:
                raise ValueError("查询表的范围或资料已变化，请重新登记。")

    def beat(self):
        """Show every two minutes or so that the research is alive: a page counts a row running for twenty minutes
        as killed by a restart. The extraction owns the row and compares every write with its claim, so it is told
        and the research follows."""
        from datetime import timedelta
        now = timezone.now()
        if not self.keep_alive or now-self.beaten<timedelta(minutes=2): return
        self.beaten = now
        self.started = self.keep_alive() or self.started
