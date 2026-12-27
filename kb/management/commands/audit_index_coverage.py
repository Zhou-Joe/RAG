"""Inventory deterministic vector IDs and table row counts without re-running OCR."""

from collections import Counter
import json
from pathlib import Path

from chromadb.errors import NotFoundError
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from kb import media_coverage as media, pipeline
from kb.document_cleanup import document_lock
from kb.feeds import is_current_feed_document, is_nonembedded_feed_document
from kb.index_batches import text_chunk_ids
from kb.models import Document, KnowledgeBase, TrackerRow
from kb.personal_services import document_routes, use_routes
from kb.provenance import load_content_list


def _check_vectors(doc, totals, queue):
    slug = doc.kb.slug
    cl = load_content_list(doc.pk) or []
    images, _ = media.media_items(doc, cl)
    pages = media.page_count(doc)
    chunks = []
    if doc.md_content and not (doc.file_type == "image" and doc.kb.purpose == "gallery"):
        chunks, _ = pipeline._document_text_chunks(doc, doc.md_content, doc.original_name)
    totals.update(text_expected=len(chunks), images_expected=len(images), pages_expected=pages)
    if not (Path(settings.CHROMA_ROOT) / slug / "chroma.sqlite3").is_file():
        totals["no_collection"] += 1
        return
    with pipeline.closing_chroma(pipeline.chroma_client(slug)) as client:
        try:
            col = client.get_collection(pipeline._chroma_collection_name(slug), embedding_function=None)
        except NotFoundError:
            totals["no_collection"] += 1
            return
        fingerprint = (col.metadata or {}).get("embedding_fingerprint")
        current = pipeline._embedding_fingerprint(pipeline.embedding_settings())
        ids = text_chunk_ids(chunks, doc.pk, fingerprint or current)
        count = len(media.present(col, ids))
        indexed = len(media.present(col, images))
        rendered = len(media.present(col, (f"page-{doc.pk}-{n}" for n in range(pages))))
    totals.update(text_verified=count, images_verified=indexed, pages_verified=rendered)
    if count != len(ids):
        # Legacy text chunks may have random IDs. Never re-create, delete or
        # re-attribute them based on a filename.
        totals["unverified_text_documents"] += 1
    if fingerprint != current:
        totals["unverified_model"] += 1
        return
    stats = media.coverage(len(images), indexed, pages, rendered)
    if stats["missing"]:
        totals["missing_media"] += stats["missing"]
        if queue:
            # Recheck under the document work lock. Never publish a count
            # derived from a changed import, model or page toggle.
            if count == len(ids):
                stats["text_count"] = count
            changed = Document.objects.filter(
                pk=doc.pk,
                status="completed",
                updated_at=doc.updated_at,
                media_revision=doc.media_revision,
                media_coverage=doc.media_coverage,
            ).update(media_coverage=stats, media_retry_at=timezone.now())
            totals["queued" if changed else "busy"] += 1


def _check(pk, totals, queue):
    with document_lock(pk, blocking=False) as live:
        if not live:
            totals["busy"] += 1
            return
        doc = (
            Document.objects.select_related("kb__parent")
            .defer("html_content")
            .filter(pk=pk, status="completed")
            .first()
        )
        if not doc or not is_current_feed_document(doc) or is_nonembedded_feed_document(doc):
            totals["skipped"] += 1
            return
        if doc.uses_spreadsheet_rows:
            # Tracker rows may have been intentionally removed. Audit only.
            expected = int(json.loads(doc.md_content)["row_count"])
            actual = TrackerRow.objects.filter(document=doc, source_row__isnull=False, status="done").count()
            totals.update(rows_expected=expected, rows_present=actual)
        else:
            with use_routes(document_routes(pk)):
                _check_vectors(doc, totals, queue)


class Command(BaseCommand):
    help = "核对已完成文档的正文、插图、整页向量和表格行数。默认只读，--queue-media 仅安排缺失的视觉向量。"

    def add_arguments(self, parser):
        parser.add_argument("--kb", help="知识库 slug，含其子库")
        parser.add_argument("--queue-media", action="store_true", help="由入库进程补建缺失的图片与整页向量")

    def handle(self, *args, **options):
        qs = Document.objects.filter(status="completed")
        slug = options.get("kb")
        if slug:
            if not KnowledgeBase.objects.filter(slug=slug).exists():
                raise CommandError("未找到指定知识库。")
            qs = qs.filter(Q(kb__slug=slug) | Q(kb__parent__slug=slug))
        totals = Counter()
        # Don't hold a SQLite cursor open while checking Chroma and scheduling repairs.
        last = None
        while True:
            page = qs if last is None else qs.filter(pk__gt=last)
            ids = list(page.order_by("pk").values_list("pk", flat=True)[:100])
            if not ids:
                break
            for pk in ids:
                totals["documents"] += 1
                try:
                    _check(pk, totals, options["queue_media"])
                except Exception as exc:
                    totals["errors"] += 1
                    self.stderr.write(f"{pk} · {type(exc).__name__}")
            last = ids[-1]
        self.stdout.write(json.dumps(dict(totals, queued=totals["queued"]), sort_keys=True))
        if totals["errors"]:
            raise CommandError("部分文档未能完成核对，详见上方错误类型。")
