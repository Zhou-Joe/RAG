"""Remove a confirmed set of documents while retaining the KB and its other records."""
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.http import Http404

from . import access, sharepoint_sync
from .models import Document, FeedRecord, KnowledgeBase, SharePointFile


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


def _remove_uploads(kb, documents):
    from .pipeline import _refresh_ingestion_counts
    from .document_cleanup import schedule

    libraries = {}
    ids = {doc.pk for doc in documents}
    siblings = Document.objects.filter(kb_id__in={doc.kb_id for doc in documents}).exclude(pk__in=ids)
    surviving = set(siblings.order_by().values_list("kb_id", "original_name"))
    occupied = {pk for pk, _ in surviving}
    for doc in documents:
        libraries[doc.kb_id] = doc.kb
        schedule(doc, empty_child=kb.is_folder and doc.kb.parent_id == kb.pk and doc.kb_id not in occupied,
                 shared_name=(doc.kb_id, doc.original_name) in surviving)
    _, counts = Document.objects.filter(pk__in=ids).only("tracker_item_id", "file").delete()
    if counts.get(Document._meta.label, 0) != len(documents):
        raise ValueError("文档列表已变化，请刷新后重试。")

    # Uploads in a folder normally own a physical child KB. Remove only empty
    # children; a standalone KB remains editable even after its last file is gone.
    empty = []
    for lib in libraries.values():
        if kb.is_folder and lib.parent_id == kb.pk and lib.pk not in occupied:
            empty.append(lib.pk)
        else:
            _refresh_ingestion_counts(lib)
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
