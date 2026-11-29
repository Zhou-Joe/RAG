"""Scoped outline navigation for the chat agent. Only explicit reads become evidence."""
import json
from itertools import islice
from uuid import UUID

from django.db.models import Q

from .document_outline import document_index, passage_source
from .models import Document


def outline_tools(allowed, selection, *, allowed_document=None, record_id=None):
    def resolve(kb_slug, source):
        clause = Q(original_name=source)
        try:
            clause |= Q(pk=UUID(source))
        except (ValueError, AttributeError, TypeError):
            pass
        from .feeds import is_current_feed_document
        library = Q(kb__slug=kb_slug) | Q(kb__parent__slug=kb_slug, kb__parent__is_folder=True)
        docs = Document.objects.select_related("kb__parent").defer("html_content", "md_content").filter(
            clause, library, status=Document.Status.COMPLETED)
        found = [doc for doc in docs if allowed(doc.kb) and (not allowed_document or allowed_document(doc))
                 and is_current_feed_document(doc)]
        if len(found) != 1:
            if found:
                return None, json.dumps({"choose_doc_id": [str(d.pk) for d in found]}, ensure_ascii=False)
            return None, "在当前资料范围内找不到这份可读文档。"
        return found[0], None

    def kb_document_outline(kb_slug: str, source: str, offset: int = 0) -> str:
        """Open one manual's section directory using its exact filename or doc_id. Returns revision, section IDs,
        physical pages and short navigation previews. Use next_offset for more. Use kb_section_passages for evidence."""
        doc, error = resolve(kb_slug, source)
        if error:
            return error
        if offset < 0:
            return "offset 必须大于或等于 0。"
        index = document_index(doc)
        sections = []
        for node in index["nodes"][offset:offset + 40]:
            text = index["units"][node["unit"]]["text"]
            sections.append({key: node[key] for key in ("id", "title", "depth", "page", "end_page")}
                            | {"preview": text[:130]})
        return json.dumps({"doc_id": str(doc.pk), "kb_slug": doc.kb.slug, "name": doc.original_name, "revision": index["revision"],
                           "pages": max((u["page"] or 0 for u in index["units"]), default=0) or None,
                           "sections": sections, "next_offset": offset + 40 if offset + 40 < len(index["nodes"]) else None},
                          ensure_ascii=False)

    def kb_section_passages(kb_slug: str, source: str, revision: str, section: str = "",
                            pages: list[int] | None = None, offset: int = 0) -> str:
        """Find original passages in one outline section or specified physical pages (one-based, can be nonadjacent).
        Use revision from kb_document_outline, then kb_read_chunks and kb_select_evidence. Offset continues this selection."""
        doc, error = resolve(kb_slug, source)
        if error:
            return error
        index = document_index(doc)
        if revision != index["revision"]:
            return "目录已更新，请重新调用 kb_document_outline。"
        if offset < 0 or (pages is not None and (len(pages) > 20 or any(type(p) is not int or p < 1 for p in pages))):
            return "页码必须是正整数，每次最多 20 页；offset 必须大于或等于 0。"
        first, end = 0, len(index["units"])
        if section:
            node = next((n for n in index["nodes"] if n["id"] == section), None)
            if node is None:
                return "找不到该章节，请查看目录。"
            first, end = node["unit"], node["last"] + 1
        wanted = set(pages or [])
        rows = []
        matches = (i for i in range(first, end) if index["units"][i]["text"] and
                   (not wanted or index["units"][i]["page"] in wanted))
        batch = list(islice(matches, min(offset, end), min(offset, end) + 9))
        for i in batch[:8]:
            unit = index["units"][i]
            row = {"source": doc.original_name, "doc_id": str(doc.pk), "text": unit["text"],
                   "page_label": f'第 {unit["page"]} 页' if unit["page"] else "",
                   "outline_source": passage_source(index, i), "section": node["title"] if section else ""}
            if record_id:
                row["record_excerpt"] = record_id
            rows.append(row)
        result = json.loads(selection.discover(rows, [doc.kb.slug], limit=8))
        result["next_offset"] = offset + 8 if len(batch) > 8 else None
        return json.dumps(result, ensure_ascii=False)

    return [kb_document_outline, kb_section_passages]
