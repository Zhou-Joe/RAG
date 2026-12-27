"""Link verified PDF pages or one optional attachment, restricted to current row members."""
from django.urls import reverse


def _attachments(saved, members):
    if not members or not isinstance(saved, dict):
        return
    for label, refs in saved.items():
        if isinstance(refs, list):
            pages, first = {}, None
            for ref in refs:
                doc_id = ref.get("doc_id") if isinstance(ref, dict) else None
                if isinstance(doc_id, str) and doc_id in members:
                    first = first or doc_id
                    page = ref.get("pdf_page")
                    if type(page) is int and page > 0:
                        pages[doc_id, page] = None
            if pages:
                yield label, [{"doc_id":doc_id, "pdf_page":page} for doc_id, page in pages]
            elif first and len(members) > 1:
                yield label, [{"doc_id":first}]


def compact_field_sources(row, saved):
    """On a write, keep manual corrections and one current attachment per field."""
    if not isinstance(saved, dict):
        return {}
    result = {label: None for label, refs in saved.items() if refs is None}
    if row.item_id and len(saved) > len(result):
        from .models import Document
        docs = (Document.objects.filter(archive_record__projects=row.item.project_id) if row.item.project_id
                else Document.objects.filter(tracker_item_id=row.item_id))
        members = {str(pk) for pk in docs.values_list("pk", flat=True)}
        result.update(_attachments(saved, members))
    elif row.document_id:
        result.update(_attachments(saved, {str(row.document_id)}))
    return result


def field_links(saved, members, labels):
    def link(ref):
        doc_id, page = ref["doc_id"], ref.get("pdf_page")
        return {"name": members[doc_id].original_name + (f" · p.{page}" if page else ""),
                "url": reverse("kb:document_html", args=[doc_id]) + (f"?page={page}" if page else "")}
    return {label: [link(ref) for ref in refs] for label, refs in _attachments(saved, members) if label in labels}
