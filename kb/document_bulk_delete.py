"""Remove a confirmed set of documents while retaining the KB and its other records."""
from collections import defaultdict
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.http import Http404

from . import access, sharepoint_sync
from .models import Document, FeedRecord, KnowledgeBase, SharePointFile


def _after_commit(action, *args, **kwargs):
    transaction.on_commit(lambda: action(*args, **kwargs), robust=True)


def _sync_selection(kb, ids, documents):
    """Never expand a confirmed deletion to include an unseen replacement revision."""
    remote = {}
    pairs = (SharePointFile.objects.select_for_update(of=("self",)).select_related("source")
             .filter(Q(current_id__in=ids) | Q(pending_id__in=ids)).order_by("pk"))
    for item in pairs:
        revisions = {item.current_id, item.pending_id} - {None}
        if (item.source.kb_id != (kb.parent_id or kb.pk) or item.excluded_name
                or not revisions <= ids or revisions.intersection(remote)):
            raise ValueError("同步文件的版本已变化，请刷新并确认要删除的全部版本。")
        remote.update(dict.fromkeys(revisions, item.remote_id))
    for doc in documents:
        if (doc.file.name or "").startswith("documents/sharepoint/") and doc.pk not in remote:
            raise ValueError("同步文件的来源已变化，请刷新后重试。")
    return remote


def _one_tracker_refresh(documents):
    # The Document post-delete signal removes the empty tracker item, or refreshes
    # its surviving members. Only one selected member needs to fire it per item.
    seen, detach = set(), []
    for doc in documents:
        if doc.tracker_item_id in seen:
            detach.append(doc.pk)
        elif doc.tracker_item_id:
            seen.add(doc.tracker_item_id)
    if detach:
        Document.objects.filter(pk__in=detach).update(tracker_item=None)


def _clean_shared_name(doc, markdown, chunk_ids):
    """Legacy multi-file collections may have two originals named e.g. report.pdf."""
    from chromadb.errors import NotFoundError
    from . import folder_vectors, keyword_index
    from .index_batches import text_chunk_ids
    from .pipeline import _chroma_collection_name, _document_text_chunks, chroma_client, closing_chroma

    slug = doc.kb.slug
    try:
        with folder_vectors.source_write(slug), closing_chroma(chroma_client(slug)) as client:
            try:
                collection = client.get_collection(_chroma_collection_name(slug), embedding_function=None)
            except NotFoundError:
                return
            # Some text and image chunks have no provenance (e.g. plain TXT).
            matches = collection.get(where={"source": doc.original_name}, include=[])["ids"]
            chunk_ids.update(cid for cid in matches if cid.startswith((f"img-{doc.pk}-", f"page-{doc.pk}-")))
            if markdown:
                chunks, _ = _document_text_chunks(doc, markdown, doc.original_name)
                fingerprint = (collection.metadata or {}).get("embedding_fingerprint")
                chunk_ids.update(text_chunk_ids(chunks, doc.pk, fingerprint))
            ids = list(chunk_ids)
            for start in range(0, len(ids), 256):
                collection.delete(ids=ids[start:start + 256])
    finally:
        if chunk_ids:
            keyword_index.delete_ids(slug, chunk_ids)


def _remove_uploads(kb, documents):
    from .pipeline import _refresh_ingestion_counts

    names = defaultdict(set)
    ids = {doc.pk for doc in documents}
    siblings = Document.objects.filter(kb_id__in={doc.kb_id for doc in documents}).exclude(pk__in=ids)
    surviving = set(siblings.order_by().values_list("kb_id", "original_name"))
    for doc in documents:
        names[doc.kb].add(doc.original_name)
        if (doc.kb_id, doc.original_name) in surviving:
            chunks = set(doc.provenance.values_list("chunk_id", flat=True))
            _after_commit(_clean_shared_name, doc, doc.md_content, chunks)
    _, counts = Document.objects.filter(pk__in=ids).only("tracker_item_id", "file").delete()
    if counts.get(Document._meta.label, 0) != len(documents):
        raise ValueError("文档列表已变化，请刷新后重试。")

    retained_files = set(Document.objects.filter(file__in={d.file.name for d in documents if d.file})
                         .order_by().values_list("file", flat=True))
    for doc in documents:
        if doc.file and doc.file.name not in retained_files:
            _after_commit(doc.file.delete, save=False)
        _after_commit(sharepoint_sync.discard_revision_files, doc.pk)

    # Uploads in a folder normally own a physical child KB. Remove only empty
    # children; a standalone KB remains editable even after its last file is gone.
    occupied = {pk for pk, _ in surviving}
    empty = []
    for lib, sources in names.items():
        if kb.is_folder and lib.parent_id == kb.pk and lib.pk not in occupied:
            empty.append(lib.pk)
            _after_commit(sharepoint_sync._clean_indexes, lib.slug, "", True)
        else:
            _refresh_ingestion_counts(lib)
            for source in sources:
                if (lib.pk, source) not in surviving:
                    _after_commit(sharepoint_sync._clean_indexes, lib.slug, source, False)
    if empty:
        KnowledgeBase.objects.filter(pk__in=empty, parent=kb, documents__isnull=True).delete()


@transaction.atomic
def delete_documents(user, kb, document_ids):
    """Delete exactly the listed UUIDs or roll back the entire selection, including sync exclusions."""
    from .views import _scope_docs

    if not access.can_manage_kb(user, kb):
        raise Http404
    try:
        ids = {UUID(str(pk)) for pk in document_ids}
    except (TypeError, ValueError) as exc:
        raise ValueError("文档编号无效。") from exc
    if not ids:
        return 0
    docs = list(_scope_docs(kb, user, include_disabled=True).filter(access.managed_q(user, "kb__"), pk__in=ids)
                .select_for_update(of=("self", "kb")).select_related("kb")
                .only("pk", "kb__slug", "kb__parent_id", "kb__purpose", "file", "file_type", "original_name", "tracker_item_id")
                .order_by("pk"))
    if len(docs) != len(ids):
        raise Http404
    if any(doc.kb.slug.startswith("syncitem-") for doc in docs) or FeedRecord.objects.filter(
            Q(kb_id__in={doc.kb_id for doc in docs}) | Q(document_id__in=ids) | Q(pending_document_id__in=ids)).exists():
        raise ValueError("所选内容包含由数据源管理的自动更新文档，请取消选择这些文档后重试。")
    remote = _sync_selection(kb, ids, docs)
    _one_tracker_refresh(docs)
    for key in sorted(set(remote.values())):
        if sharepoint_sync.exclude_folder_file(kb.parent or kb, key, user) is None:
            raise ValueError("同步文件已变化，请刷新后重试。")
    manual = [doc for doc in docs if doc.pk not in remote]
    if manual:
        _remove_uploads(kb, manual)
    return len(ids)
