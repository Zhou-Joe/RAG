"""Resolve index hits against current database owners, including legacy indices."""
import re
from functools import lru_cache
from uuid import UUID

from django.db.models import Exists, OuterRef, Q

_MEDIA = re.compile(r"^(?:img|page)-([0-9a-fA-F-]{36})-")


def available_documents():
    """Block a reused name only while its old indexes may still contain hits."""
    from .models import Document, DocumentCleanup
    pending = DocumentCleanup.objects.filter(kb_slug=OuterRef("kb__slug"), source=OuterRef("original_name"),
                                             completed_at__isnull=True, index_cleaned=False)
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


def selected_sources(rows):
    """Group an explicit (library, name, UUID) selection without overwriting namesakes."""
    groups = {}
    for slug, name, pk in rows:
        groups.setdefault((slug, name), set()).add(str(pk))
    selection = {}
    for (slug, name), ids in groups.items():
        selection.setdefault(slug, {})[name] = next(iter(ids)) if len(ids) == 1 else ids
    return selection


def indexed_documents():
    """Resolve legacy name eligibility in the same query as the active document IDs."""
    from .models import DocumentCleanup
    previous = DocumentCleanup.objects.filter(kb_slug=OuterRef("kb__slug"), source=OuterRef("original_name"))
    return available_documents().annotate(reused_name=Exists(previous))


class SourceOwners:
    """Owners in one physical library for one filename, captured before retrieval."""

    def __init__(self):
        self.ids = set()
        self.page_ids = set()
        self.unique = True
        self._legacy = None

    def add(self, pk, *, eligible, reused, page_embed=False):
        # A pending, failed or disabled namesake still makes name-only hits ambiguous.
        if self.ids or not eligible or reused:
            self.unique = False
        if eligible:
            self.ids.add(str(pk))
            if page_embed:
                self.page_ids.add(str(pk))

    def __bool__(self):
        return bool(self.ids)

    def resolve(self, row):
        cid = str(row.get("chunk_id") or "")
        media = _MEDIA.match(cid)
        owner = str(row.get("doc_id") or (media[1].lower() if media else ""))
        if media and cid.startswith("page-") and owner not in self.page_ids:
            return None
        if owner:
            return owner if owner in self.ids and matches_owner(row, owner) else None
        if not self.ids:
            return None
        if self.unique and not cid.startswith("ingest-"):
            return next(iter(self.ids))
        if not cid:
            return None
        # Never infer ownership from a reused name. A legacy ID must be present in
        # the surviving document's provenance or reproducible from its own text.
        if self._legacy is None:
            self._legacy = _legacy_owners(self.ids)
        return self._legacy.get(cid)


@lru_cache(maxsize=128)
def _legacy_chunk_ids(pk, updated_at, slug, name):
    """Cache only deterministic IDs, never file contents, across repeat searches."""
    from pathlib import Path
    from chromadb.errors import NotFoundError
    from django.conf import settings
    from .models import Document
    from .index_batches import text_chunk_ids
    from .pipeline import (_chroma_collection_name, _document_text_chunks, _embedding_fingerprint,
                           chroma_client, closing_chroma, embedding_settings)

    doc = (Document.objects.filter(pk=pk, updated_at=updated_at, kb__slug=slug, original_name=name)
           .select_related("kb").defer("html_content", "pdf_report_map").first())
    if not doc or not doc.md_content:
        return ()
    try:
        chunks, _ = _document_text_chunks(doc, doc.md_content, name)
    except ValueError:
        return ()
    # Reproduce the original checkpoint ID, even if the embedding settings have
    # since changed. A keyword-only library may no longer have a collection.
    collection = None
    if (Path(settings.CHROMA_ROOT) / slug / "chroma.sqlite3").is_file():
        with closing_chroma(chroma_client(slug)) as client:
            try:
                collection = client.get_collection(_chroma_collection_name(slug), embedding_function=None)
                fingerprint = (collection.metadata or {}).get("embedding_fingerprint")
            except NotFoundError:
                pass
    if collection is None:
        fingerprint = _embedding_fingerprint(embedding_settings())
    return tuple(text_chunk_ids(chunks, pk, fingerprint))


def _legacy_owners(ids):
    from .models import ChunkProvenance, Document

    owners = {cid: str(pk) for cid, pk in ChunkProvenance.objects.filter(document_id__in=ids)
              .values_list("chunk_id", "document_id")}
    for key in Document.objects.filter(pk__in=ids).values_list("pk", "updated_at", "kb__slug", "original_name"):
        try:
            for cid in _legacy_chunk_ids(*key):
                owners[cid] = str(key[0])
        except Exception:
            # Don't guess on storage failures. Independently proven IDs remain usable.
            from .search_coverage import report_gap
            report_gap("原文", key[2])
    return owners


def source_owners(slugs, names=None):
    from .models import Document
    docs = indexed_documents().filter(kb__slug__in=slugs)
    if names is not None:
        docs = docs.filter(original_name__in=names)
    owners = {}
    fields = ("kb__slug", "original_name", "pk", "status", "reused_name", "page_embed")
    for slug, name, pk, status, reused, enabled in docs.order_by().values_list(*fields):
        owners.setdefault((slug, name), SourceOwners()).add(
            pk, eligible=status == Document.Status.COMPLETED, reused=reused, page_embed=enabled)
    return owners


def row_owner(owners, row):
    source = owners.get(row.get("source"))
    return source.resolve(row) if source else None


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
    return [row for row in results
            if (source := owners.get((row.get("kb_slug", slug), row.get("source")))) and source.resolve(row)]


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
        same_name = Document.objects.filter(kb_id=OuterRef("kb_id"), original_name=OuterRef("original_name")).exclude(pk=OuterRef("pk"))
        docs = docs.annotate(reused_name=Exists(previous) | Exists(same_name))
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
                    or (str(row.get("chunk_id", "")).startswith("page-") and not doc.page_embed)
                    or not matches_owner(row, str(doc.pk))):
            doc = None
        result.append(doc)
    return result
