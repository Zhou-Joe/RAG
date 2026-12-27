"""Resolve index hits against current database owners, including legacy indices."""
import re
from uuid import UUID

from django.db.models import Exists, OuterRef, Q

_MEDIA = re.compile(r"^(?:img|page)-([0-9a-fA-F-]{36})-")


def available_documents():
    """A source shared with a pending cleanup is unsafe until its old IDs are gone."""
    from .models import Document, DocumentCleanup
    pending = DocumentCleanup.objects.filter(kb_slug=OuterRef("kb__slug"), source=OuterRef("original_name"),
                                             completed_at__isnull=True)
    return Document.objects.exclude(Exists(pending))


def document_visible(doc):
    return available_documents().filter(pk=doc.pk, status=doc.Status.COMPLETED).exists()


def documents_visible(document_ids):
    """Revalidate a streamed answer in one query, independent of the number of citations."""
    from .models import Document
    try:
        ids = {UUID(str(pk)) for pk in document_ids}
    except ValueError:
        return False
    return available_documents().filter(pk__in=ids, status=Document.Status.COMPLETED).count() == len(ids)


def source_owners(slugs, names=None):
    """Do not let one of several same-name files inherit the others' unscoped chunks."""
    from .models import Document
    docs = available_documents().filter(kb__slug__in=slugs)
    if names is not None:
        docs = docs.filter(original_name__in=names)
    owners = {}
    for slug, name, pk, status in docs.order_by().values_list("kb__slug", "original_name", "pk", "status"):
        key = slug, name
        owners[key] = str(pk) if status == Document.Status.COMPLETED and key not in owners else None
    return owners


def matches_owner(row, owner):
    if not owner or row.get("doc_id") and str(row["doc_id"]) != owner:
        return False
    # Media IDs embed the original UUID even if legacy vector metadata has only the filename.
    match = _MEDIA.match(str(row.get("chunk_id") or ""))
    return match is None or match[1].lower() == owner


def visible_results(results, slug=None):
    """One final query per result set, after slow storage, embedding and reranking calls."""
    if not results:
        return []
    owners = source_owners({r.get("kb_slug", slug) for r in results}, {r.get("source") for r in results})
    return [row for row in results if matches_owner(
        row, owners.get((row.get("kb_slug", slug), row.get("source"))))]


def resolve_documents(rows, scope):
    """Resolve a batch of candidate/evidence identities without rebinding a stale UUID by name."""
    from .models import Document, DocumentCleanup
    ids, names = set(), set()
    for row in rows:
        if row.get("doc_id"):
            try:
                ids.add(UUID(str(row["doc_id"])))
            except ValueError:
                continue
        elif row.get("source"):
            names.add(row["source"])
    # A hit with no UUID and a reused filename cannot be attributed reliably.
    docs = (available_documents().filter(kb__slug__in=scope, status=Document.Status.COMPLETED)
            .filter(Q(pk__in=ids) | Q(original_name__in=names))
            .select_related("kb__parent").defer("html_content", "pdf_report_map"))
    if names:
        previous = DocumentCleanup.objects.filter(kb_slug=OuterRef("kb__slug"), source=OuterRef("original_name"))
        docs = docs.annotate(reused_name=Exists(previous))
    by_pk, by_name = {}, {}
    for doc in docs:
        by_pk[str(doc.pk)] = doc
        if not names:
            continue
        for key in ((doc.kb.slug, doc.original_name), (None, doc.original_name)):
            by_name[key] = None if doc.reused_name or key in by_name else doc
    result = []
    for row in rows:
        slug, name = row.get("kb_slug"), row.get("source")
        doc = by_pk.get(str(row["doc_id"])) if row.get("doc_id") else by_name.get((slug, name))
        if doc and ((slug and slug != doc.kb.slug) or (name and name != doc.original_name)
                    or not matches_owner(row, str(doc.pk))):
            doc = None
        result.append(doc)
    return result
