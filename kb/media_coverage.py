"""Retry missing media vectors without re-running OCR or replacing working text indexes."""

import logging
from datetime import timedelta

from django.db import close_old_connections, transaction
from django.utils import timezone

from .document_cleanup import document_work
from .models import Document
from .personal_services import document_routes, use_routes

DELAYS = (60, 300, 1800)
logger = logging.getLogger(__name__)


def coverage(images, indexed, pages=0, rendered=0, *, attempts=0):
    missing = max(0, images - indexed) + max(0, pages - rendered)
    return dict(
        images=images,
        indexed=indexed,
        pages=pages,
        rendered=rendered,
        missing=missing,
        attempts=attempts if missing else 0,
    )


def due(stats):
    n = stats.get("attempts", 0)
    if stats.get("missing") and not stats.get("unsupported") and n < len(DELAYS):
        return timezone.now() + timedelta(seconds=DELAYS[n])


def save(doc, stats):
    if stats["images"] or stats["pages"] or doc.media_coverage:
        Document.objects.filter(pk=doc.pk, media_revision=doc.media_revision).update(
            media_coverage=stats, media_retry_at=due(stats)
        )


def present(collection, ids):
    ids = list(ids)
    known = set()
    for start in range(0, len(ids), 500):
        known.update(collection.get(ids=ids[start : start + 500], include=[])["ids"])
    return known


def page_count(doc):
    from .pdf_pages import PdfPages

    if doc.page_embed and doc.file_type == "pdf":
        with PdfPages(doc.file.path) as pdf:
            return len(pdf)
    return 0


def media_items(doc, cl):
    from . import pipeline as p

    image_only = doc.file_type == "image" or (
        doc.file_type != "pdf"
        and doc.kb.purpose == "drawings"
        and doc.drawing_sheets.exclude(data__kind="not_drawing").exclude(image="").exists()
    )
    items = p._image_chunks(
        doc.md_content, doc.original_name, doc.pk, cl, min_bytes=1 if image_only else p._IMG_MIN_BYTES
    )
    return {f"img-{doc.pk}-{c.metadata['image']}": (c, path) for c, path in items}, image_only


def _fill(doc, stats):
    from . import pipeline as p
    from .provenance import load_content_list

    cl = load_content_list(doc.pk) or []
    keyed, image_only = media_items(doc, cl)
    pages = page_count(doc)
    with p._chroma_writer(doc.kb.slug) as vs:
        col = vs._collection
        fingerprint = (col.metadata or {}).get("embedding_fingerprint")
        if fingerprint and fingerprint != p._embedding_fingerprint(p.embedding_settings()):
            raise ValueError("向量模型已更换，需重建索引。")
        if not p.supports_image_embedding(vs._embedding_function):
            return {**stats, "unsupported": True}
        known = present(col, keyed)
        missing = [item for cid, item in keyed.items() if cid not in known]
        for i in range(0, len(missing), 16):
            p._index_image_chunks(
                vs, missing[i : i + 16], doc.kb.slug, doc.original_name, doc.pk, image_only=image_only
            )
        if pages:
            p._index_page_chunks(vs, doc, doc.kb.slug, cl, page_count=pages, missing_only=True)
        indexed = len(present(col, keyed))
        rendered = len(present(col, (f"page-{doc.pk}-{n}" for n in range(pages))))
    # Missing source files are not a successful repair.
    return coverage(
        max(stats.get("images", 0), len(keyed)),
        indexed,
        pages,
        rendered,
        attempts=stats.get("attempts", 0) + 1,
    )


def repair(pk):
    from .pipeline import _refresh_ingestion_counts

    with document_work(pk, blocking=False) as live:
        if not live:
            return
        doc = (
            Document.objects.select_related("kb")
            .filter(pk=pk, status="completed", media_retry_at__lte=timezone.now())
            .first()
        )
        if not doc:
            return
        from .feeds import is_current_feed_document, is_nonembedded_feed_document

        if (
            doc.uses_spreadsheet_rows
            or not is_current_feed_document(doc)
            or is_nonembedded_feed_document(doc)
        ):
            Document.objects.filter(
                pk=pk, media_revision=doc.media_revision, media_retry_at=doc.media_retry_at
            ).update(media_retry_at=None, media_coverage={})
            return
        old = doc.media_coverage
        try:
            with use_routes(document_routes(pk)):
                stats = _fill(doc, old)
        except Exception:
            logger.exception("补建图片索引失败 doc=%s", pk)
            stats = {**old, "attempts": old.get("attempts", 0) + 1}
        with transaction.atomic():
            target = Document.objects.select_for_update().filter(
                pk=pk,
                status="completed",
                media_revision=doc.media_revision,
                media_retry_at=doc.media_retry_at,
            )
            if not target.exists():
                return
            count = max(
                0,
                old.get("text_count", doc.chunk_count - old.get("indexed", 0) - old.get("rendered", 0))
                + stats.get("indexed", 0)
                + stats.get("rendered", 0),
            )
            detail = doc.stage_detail.replace(
                f"已完成 · {doc.chunk_count} 个片段", f"已完成 · {count} 个片段", 1
            )
            # Vector coverage is not a source revision. Changing updated_at here
            # would invalidate an in-flight reference extraction for the same PDF.
            target.update(
                media_coverage=stats,
                media_retry_at=due(stats),
                chunk_count=count,
                stage_detail=detail,
            )
            if count != doc.chunk_count:
                _refresh_ingestion_counts(doc.kb)


def drain():
    close_old_connections()
    try:
        ids = (
            Document.objects.filter(status="completed", media_retry_at__lte=timezone.now())
            .order_by("media_retry_at")
            .values_list("pk", flat=True)[:5]
        )
        for pk in list(ids):
            repair(pk)
    except Exception:
        logger.exception("图片索引补建队列异常")
    finally:
        close_old_connections()
