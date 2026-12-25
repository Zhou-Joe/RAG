"""User-selected sources for a chat. A thread keeps its original source."""
from dataclasses import dataclass
import json

from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404

from . import access
from .models import Document, KnowledgeBase, TrackerRow
from .tracker_items import active_record_rows, visible_items
from .tracker_tool_schema import TrackerFilter, TrackerGroup, TrackerMetric
from .tracker_subtables import available_details, detail_selection, inherited_fields


def visible_record_rows(user):
    docs = Document.objects.filter(access.visible_q(user, "kb__")).exclude(status__in=(Document.Status.SUPERSEDED, Document.Status.DISABLED))
    sources = Q(item__isnull=True, document__isnull=True) | Q(document__in=docs) | visible_items(docs)
    return active_record_rows(TrackerRow.objects.filter(sources, access.kb_q(user, "tracker__kb__")).filter(
        Q(tracker__enabled=True) | access.managed_q(user, "tracker__kb__")))


@dataclass
class ChatScope:
    kb: KnowledgeBase
    row: TrackerRow | None = None

    def public(self):
        return {"kb": self.kb.slug, "kb_name": self.kb.name, "row": self.row.pk if self.row else None,
                **({"report_number": self.row.report_number} if self.row and self.row.report_number else {}),
                "name": self.row.record_name if self.row else self.kb.name}

    def documents(self, user):
        from .views import _scope_docs
        docs = _scope_docs(self.kb, user)
        if not self.row:
            return docs
        if self.row.item_id and self.row.item.project_id:
            return docs.filter(archive_record__projects=self.row.item.project_id)
        return docs.filter(tracker_item_id=self.row.item_id) if self.row.item_id else docs.filter(pk=self.row.document_id)

    def slugs(self, user):
        if self.row:
            return {self.kb.slug, *self.documents(user).values_list("kb__slug", flat=True)}
        if not self.kb.is_folder:
            return {self.kb.slug}
        children = self.kb.children.filter(is_folder=False).filter(access.visible_q(user))
        return {self.kb.slug, *access.model_source_libraries(children).values_list("slug", flat=True)}


def resolve(user, slug, row_id=None):
    if not slug and row_id in (None, ""):
        return None
    kb = get_object_or_404(access.model_source_libraries(KnowledgeBase.objects.filter(access.kb_q(user))), slug=slug)
    if row_id in (None, ""):
        return ChatScope(kb)
    if not str(row_id).isascii() or not str(row_id).isdigit() or len(str(row_id)) > 18:
        raise Http404("记录不存在")
    from .views import _editable_tracker_rows
    tracker = getattr(kb, "tracker", None)
    if not tracker or not (tracker.enabled or access.can_manage_kb(user, kb)):
        raise Http404("记录不存在")
    row = get_object_or_404(_editable_tracker_rows(tracker, kb, user).select_related("item", "document"), pk=row_id)
    return ChatScope(kb, row)


def contains_source(user, row_id, doc, *, text=None):
    if type(row_id) is not int or row_id < 1:
        return False
    from .active_fields import field_selection_owner
    from .spreadsheet_rows import uses_rows
    owner = field_selection_owner(doc.kb)
    if uses_rows(doc) or (owner is not None and owner.active_fields is not None):
        return False
    source = Q(document_id=doc.pk) | Q(item__project__records__document_id=doc.pk)
    if doc.tracker_item_id:
        source |= Q(item_id=doc.tracker_item_id)
    rows = visible_record_rows(user).filter(source, pk=row_id)
    if text is None:
        return rows.exists()
    ref = rows.values_list("report_source", flat=True).first()
    if ref is None:
        return False
    if ref:
        from .pdf_reports import section_lines
        try:
            return text in "\n".join(line.text for line in section_lines(doc, ref))
        except ValueError:
            return False
    return text in (doc.md_content or "")


def record_tools(scope, actor, tracker_query, selection, document_allowed):
    """Offer only row-filtered queries and exact reads of this record's source documents."""
    def current():
        return resolve(actor, scope["kb"], scope["row"])

    def record_sources(offset: int = 0) -> str:
        """List this record's visible fields and source documents. Offset pages the source list."""
        if not 0 <= offset <= 1000000:
            return "offset 无效"
        bound = current()
        docs = bound.documents(actor).select_related("kb__parent").order_by("created_at", "pk")
        batch = list(docs.only("pk", "kb", "kb__slug", "kb__parent", "original_name", "status")[offset:offset+41])
        return json.dumps({"record": bound.row.record_name, "status": bound.row.status,
            **({"start_page": bound.row.report_source.get("page"), "end_page": bound.row.report_source.get("end_page")}
               if bound.row.report_number else {}),
            "fields": inherited_fields(bound.row.tracker),
            "subtables": {f["label"]: [c["label"] for c in f["fields"]]
                          for f in available_details(bound.row.tracker)},
            "sources": [{"id": str(d.pk), "kb_slug": d.kb.slug, "name": d.original_name, "status": d.status} for d in batch[:40]
                        if document_allowed(d.kb)],
            "next_offset": offset + 40 if len(batch) > 40 else None}, ensure_ascii=False)

    def read_record_fields(columns: list[str] | None = None, subtable: str = "",
                           filters: list[TrackerFilter] | None = None, offset: int = 0,
                           metrics: list[TrackerMetric] | None = None, group_by: list[TrackerGroup] | None = None) -> str:
        """Read this record only. Use subtable from record_sources and select its fields in columns.
        For all matching details use metrics (count, sum, avg, min, max, distinct_count) and optional group_by."""
        bound = current()
        try:
            subtable, columns = detail_selection(bound.row.tracker, columns, subtable)
        except ValueError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False)
        if subtable:
            return tracker_query.call("lookup", kb_slug=bound.kb.slug, subtable=subtable, columns=columns,
                                      filters=[{"field": "$parent_id", "op": "eq", "value": str(bound.row.pk)},
                                               *(filters or [])], offset=offset, metrics=metrics, group_by=group_by)
        if filters or offset or metrics or group_by:
            return "筛选、分页和统计明细请指定 subtable。"
        return tracker_query.call("lookup", kb_slug=bound.kb.slug, sheet_id=None, status="all", columns=columns,
                                  filters=[{"field": "$row_id", "op": "eq", "value": str(bound.row.pk)}], limit=1)

    def read_record_source(document_id: str, contains: str = "", offset: int = 0) -> str:
        """Find exact OCR/Markdown passages in one source from record_sources. Offset is a character position.
        Read and cite returned candidates with kb_read_chunks and kb_select_evidence."""
        from uuid import UUID
        if len(contains) > 250 or not 0 <= offset <= 100000000:
            return "检索参数无效"
        try:
            pk = UUID(document_id)
        except (ValueError, TypeError):
            return "找不到来源文件"
        bound = current()
        doc = bound.documents(actor).select_related("kb__parent").filter(pk=pk, status=Document.Status.COMPLETED).first()
        if not doc or not document_allowed(doc.kb):
            return "此记录中没有可读取的该来源文件"
        if bound.row.report_source:
            from .pdf_reports import section_lines
            try:
                markdown = "\n".join(line.text for line in section_lines(doc, bound.row.report_source))
            except ValueError as exc:
                return str(exc)
        else:
            markdown = doc.md_content or ""
        start = offset
        if contains:
            import re
            hit = re.compile(re.escape(contains), re.IGNORECASE).search(markdown, offset)
            if not hit:
                return "来源文件中未找到该文本"
            start = max(offset, hit.start() - 300)
        end = min(len(markdown), start + 6000)
        rows = [{"text": markdown[i:i + min(1500, end-i)], "doc_id": str(pk), "kb_slug": doc.kb.slug,
                 "source": doc.original_name, "record_excerpt": scope["row"]} for i in range(start, end, 1500)]
        result = json.loads(selection.discover(rows, [doc.kb.slug], query=contains, limit=4))
        result["next_offset"] = end if end < len(markdown) else None
        return json.dumps(result, ensure_ascii=False)

    return [record_sources, read_record_fields, read_record_source]
