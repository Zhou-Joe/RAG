"""Bounded OCR previews and on-demand page text within the caller's document scope."""
from django.db.models.functions import Substr

from .document_outline import _block_text
from .pdf_pages import PdfError, PdfPages
from .provenance import load_content_list
from .spreadsheet_rows import row_documents_q


def pdf_text_pages(doc, first, last, chars):
    """Read only the requested pages. Keep physical page numbers; never guess them from flat Markdown."""
    pages, count = {}, 0
    for block in load_content_list(doc.pk) or ():
        if not isinstance(block, dict) or type(index := block.get("page_idx")) is not int or not 0 <= index < 100000:
            continue
        page = index + 1
        count = max(count, page)
        if first <= page <= last and len(pages.get(page, "")) < chars:
            text = _block_text(block).strip()
            if text:
                old = pages.get(page, "")
                pages[page] = (old + ("\n" if old else "") + text[:chars])[:chars]
    if doc.file:
        try:
            with PdfPages(doc.file.path) as pdf:
                count = len(pdf)
                for page in range(first, min(last, count) + 1):
                    if not pages.get(page):
                        pages[page] = (pdf.page_text(page - 1) or "").strip()[:chars]
        except (OSError, PdfError):
            pass  # OCR with a physical page number remains usable without the original.
    return [(page, txt) for page, txt in sorted(pages.items()) if txt and page <= count], count


def preview_pages(scopes, page_limit, chars):
    """Offer one excerpt per document before second pages. Stop opening files as soon as the caller stops."""
    later = [[] for _ in range(page_limit - 1)]
    for key, scope in scopes.items():
        if key[0] not in "RD" or scope.mode in ("tables", "tracker"):
            continue
        docs = (scope.documents().exclude(row_documents_q()).only("pk", "original_name", "file_type", "file")
                .annotate(preview_text=Substr("md_content", 1, chars + 1)).order_by("original_name", "pk"))
        for doc in docs.iterator(chunk_size=16):
            pages, count = pdf_text_pages(doc, 1, page_limit, chars + 1) if doc.file_type == "pdf" else ([], 0)
            if not pages and doc.preview_text:
                pages = [(None, doc.preview_text)]
            for pos, (page, text) in enumerate(pages):
                item = (key, doc.pk, doc.original_name[:100], page, count, text)
                if pos:
                    later[pos - 1].append(item)
                else:
                    yield item
    for entries in later:
        yield from entries


def page_excerpt(doc, call, report_lines=None):
    page, offset = call.get("page"), call.get("offset", 0)
    if doc.file_type != "pdf" or type(page) is not int or not 1 <= page <= 100000:
        raise ValueError("read_page 需要 PDF 的有效页码（从 1 开始）。其他文件请用 search 和 read。")
    if type(offset) is not int or not 0 <= offset < 2**31:
        raise ValueError("请使用本页返回的 next_offset。")
    if report_lines is not None:
        # Reports can share a physical page. Only the current report's lines are in scope.
        text = "\n".join(line.text for line in report_lines if line.page == page)
    else:
        pages, _ = pdf_text_pages(doc, page, page, offset + 901)
        text = pages[0][1] if pages else ""
    if not text or offset >= len(text):
        raise ValueError("当前范围内该页或位置没有可读文字。请用 search 检索，核对可见标记请用 search_pages。")
    excerpt = text[offset:offset + 900]
    return {"page": page, "offset": offset, "text": excerpt, "name": doc.original_name[:100],
            **({"next_offset": offset + len(excerpt)} if offset + len(excerpt) < len(text) else {})}
