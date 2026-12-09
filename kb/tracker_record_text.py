"""Load the text of the current record while keeping each attachment identifiable."""
from django.db.models import BooleanField, Case, When

from .document_outline import _inputs
from .provenance import load_content_list
from .spreadsheet_rows import row_documents_q


def record_documents(scope, local_doc, report_lines):
    docs = scope.documents().order_by("original_name", "pk")
    if report_lines is not None:
        # Reports may share a physical page. Only the lines of this record can be sent.
        doc = docs.only("pk", "original_name").get(pk=local_doc)
        yield str(doc.pk), doc.original_name, "\n".join(line.text for line in report_lines), False
        return

    docs = docs.only("pk", "original_name", "file_type", "file", "md_content").annotate(
        rows_only=Case(When(row_documents_q(), then=True), default=False, output_field=BooleanField()))
    for doc in docs.iterator(chunk_size=8):
        text = "" if doc.rows_only else (doc.md_content or "")
        if not text.strip() and doc.file_type == "pdf":
            pages, _ = _inputs(doc, load_content_list(doc.pk))
            text = "\n".join(block for _, blocks in pages for block, _, _ in blocks if block.strip())
        yield str(doc.pk), doc.original_name, text, doc.rows_only
