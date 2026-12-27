"""Manage local documents and the revisions of synchronized files."""
import os

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone

from . import access
from .db_retry import retry_on_db_lock
from .models import DescriptionState, Document, FeedRecord, KnowledgeBase, SharePointFile, TrackerSheetSource


def retryable_revisions(kb, doc_id):
    """Only the latest local revision can re-enter indexing, never a paused or removed file."""
    return SharePointFile.objects.filter(
        Q(pending_id=doc_id) | Q(current_id=doc_id, pending__isnull=True),
        source__kb_id=kb.parent_id or kb.pk, paused=False, excluded_name="",
    )


@retry_on_db_lock(base_delay=0.05, message="文档队列繁忙，稍后重试。")
@transaction.atomic
def retry_failed(doc):
    if doc.kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        # Take the same provider lock as publish and pause. A stale click must never
        # follow the remote ID to a newer revision or revive a detached sync file.
        if (doc.file.name or "").startswith("documents/sharepoint/") or SharePointFile.objects.filter(
                Q(current_id=doc.pk) | Q(pending_id=doc.pk)).exists():
            if not retryable_revisions(doc.kb, doc.pk).select_for_update(of=("self",)).exists():
                raise ValueError("文档版本已更新，请刷新后重试。")
    return Document.objects.filter(pk=doc.pk, status=Document.Status.FAILED).update(
        status=Document.Status.PENDING, error_msg="", stage_detail="排队中，等待从保存进度继续", updated_at=timezone.now())


def lock_publication(doc):
    """Acquire provider pointers before locking their documents, in the same order as a pause."""
    if doc.kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        SharePointFile.objects.select_for_update().filter(Q(pending_id=doc.pk) | Q(current_id=doc.pk)).exists()
    elif doc.kb.slug.startswith("syncitem-"):
        FeedRecord.objects.select_for_update().filter(Q(pending_document_id=doc.pk) | Q(document_id=doc.pk)).exists()


class IndexCleanupFailed(Exception):
    """The old index could not be cleared for a replacement."""


def rebuild_index(doc, content_list, *, stage, repeat_ocr=False):
    """Replace a completed index under document_work. None means the document changed or was paused."""
    from .pipeline import _refresh_ingestion_counts, run_indexing
    from .retriever import delete_doc_vectors

    source = Document.objects.filter(pk=doc.pk, kb_id=doc.kb_id, original_name=doc.original_name,
                                     spreadsheet_revision=doc.spreadsheet_revision)
    active = source.filter(status=Document.Status.INDEXING, stage_detail=stage)
    if Document.objects.filter(kb_id=doc.kb_id, original_name=doc.original_name).exclude(pk=doc.pk).exists():
        raise IndexCleanupFailed("存在同名文档，不能按文件名清理向量。")
    # Claim before purging either index. A concurrent pause now saves INDEXING as
    # resume_status, so enabling the document queues it instead of publishing an empty index.
    target = active if doc.status == Document.Status.INDEXING else source.filter(status=Document.Status.COMPLETED)
    if not target.update(status=Document.Status.INDEXING, stage_detail=stage, chunk_count=0, updated_at=timezone.now()):
        return None
    try:
        if not delete_doc_vectors(doc.kb.slug, doc.original_name):
            if doc.status != Document.Status.COMPLETED:
                # A previous, interrupted attempt may already have removed the index.
                raise OSError("旧向量没有清理掉，请重试。")
            if not active.update(status=doc.status, stage_detail=doc.stage_detail, chunk_count=doc.chunk_count,
                                 updated_at=timezone.now()):
                return None
            raise IndexCleanupFailed("旧向量没有清理掉，文档保持原样")
        if repeat_ocr:
            queued = active.update(status=Document.Status.PENDING, md_content="", html_content="", error_msg="",
                                   stage_detail="重新识别并入库", updated_at=timezone.now())
            return 0 if queued else None
        if not active.exists():
            return None
        count = run_indexing(doc.md_content, doc.kb.slug, doc.original_name, doc_id=doc.pk, content_list=content_list)
        # Keep existing OCR and table warnings when refreshing only the vectors.
        detail = f"已完成 · {count} 个片段"
        if doc.stage_detail.startswith("已完成 · "):
            detail = doc.stage_detail.replace(f"已完成 · {doc.chunk_count} 个片段", detail, 1)
        published = active.update(status=Document.Status.COMPLETED, chunk_count=count, error_msg="",
                                  stage_detail=detail, updated_at=timezone.now())
        return count if published else None
    except IndexCleanupFailed:
        raise
    except Exception as exc:
        # A pause, removal or newer import owns its own outcome.
        if active.update(status=Document.Status.FAILED, error_msg=str(exc)[:2000], stage_detail="处理失败",
                         updated_at=timezone.now()):
            raise
        return None
    finally:
        _refresh_ingestion_counts(doc.kb)


@retry_on_db_lock(base_delay=0.05)
@transaction.atomic
def set_enabled(user, kb, doc_id, enabled, remote_id=""):
    from .pipeline import _refresh_ingestion_counts, process_document_async
    if not access.can_manage_kb(user, kb):
        raise Http404
    root = access.root_kb(kb)
    ids = [doc_id]
    pair = None
    if root.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        lookup = Q(current_id=doc_id) | Q(pending_id=doc_id)
        if remote_id and kb.pk == root.pk:
            lookup = Q(remote_id=remote_id)
        pair = SharePointFile.objects.select_for_update().filter(lookup, source__kb=root, excluded_name="").first()
        if pair:
            ids = [pair.current_id, pair.pending_id]
    if not pair:
        pair = FeedRecord.objects.select_for_update().filter(Q(document_id=doc_id) | Q(pending_document_id=doc_id),
            feed__kb=root, deleted=False).first()
        if pair:
            ids = [pair.document_id, pair.pending_document_id]
    docs = list(Document.objects.select_for_update(of=("self",)).select_related("kb__parent").filter(
        Q(kb_id=root.pk) | Q(kb__parent_id=root.pk), pk__in=ids).exclude(status=Document.Status.SUPERSEDED).defer("md_content", "html_content").order_by("pk"))
    if not docs:
        raise Http404
    if any(access.root_kb(d.kb).pk != root.pk or not access.can_manage_kb(user,d.kb) for d in docs):
        raise PermissionDenied
    if not kb.is_folder and not any(d.kb_id == kb.pk for d in docs):
        raise Http404
    if pair:
        pair.paused = not enabled
        pair.save(update_fields=["paused"])
    for doc in docs:
        fields = ["status", "resume_status", "updated_at"]
        if not enabled:
            if doc.status == Document.Status.DISABLED:
                continue
            doc.resume_status, doc.status = doc.status, Document.Status.DISABLED
            TrackerSheetSource.objects.filter(document=doc, status="running").update(status="pending", error="", updated_at=timezone.now())
            if doc.description_state in (DescriptionState.QUEUED, DescriptionState.RUNNING):
                doc.description_state = DescriptionState.DONE if doc.description else DescriptionState.WAITING
                doc.description_requested_at, doc.description_template = None, ""
                fields += ["description_state", "description_requested_at", "description_template"]
        elif doc.status == Document.Status.DISABLED:
            from .spreadsheet_rows import SUSPENDED_MODE_CHANGE
            if doc.resume_status == SUSPENDED_MODE_CHANGE:
                doc.tracker_rows.filter(source_row__isnull=False).delete()
                doc.md_content, doc.html_content, doc.html_built_at, doc.chunk_count = "", "", None, 0
                doc.error_msg, doc.stage_detail = "", "等待按新的表格入库方式处理"
                fields += ["md_content","html_content","html_built_at","chunk_count","error_msg","stage_detail"]
            doc.status = doc.resume_status if doc.resume_status in (Document.Status.COMPLETED,Document.Status.FAILED) else Document.Status.PENDING
            doc.resume_status = ""
        else:
            continue
        doc.save(update_fields=fields)
        _refresh_ingestion_counts(doc.kb)
        if enabled and os.environ.get("FOS_INGESTION_WORKER", "1") == "1":
            if doc.status == Document.Status.PENDING:
                transaction.on_commit(lambda pk=doc.pk: process_document_async(pk), robust=True)
            elif doc.status == Document.Status.COMPLETED:
                # A worker may have paused between publication and scheduling the initial extraction.
                from .ingestion import start
                from .descriptions import enqueue_import
                from .tracker import run_extraction_async
                enqueue_import(doc)
                transaction.on_commit(lambda pk=doc.pk: run_extraction_async(pk), robust=True)
                transaction.on_commit(start, robust=True)
    return docs[0].original_name
