"""Durable deletion, serialized with parsers and vector writers on Windows and Unix."""
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import json
import logging
from pathlib import Path
import shutil
from threading import local
from uuid import UUID

from django.conf import settings
from django.core.files import locks
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .db_retry import retry_on_db_lock

log = logging.getLogger(__name__)
_held = local()


@contextmanager
def document_lock(doc_id, *, blocking=True):
    key = str(UUID(str(doc_id)))
    held = getattr(_held, "ids", set())
    if key in held:
        yield blocking  # Nested writers are allowed; cleanup must wait for the writer to exit.
        return
    path = Path(settings.DATA_DIR) / "document-locks" / (key + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        acquired = locks.lock(handle, locks.LOCK_EX | (0 if blocking else locks.LOCK_NB))
        if not acquired:
            # On Windows LockFileEx can fail even for a blocking request.
            if blocking:
                raise OSError(f"Could not acquire document write lock for {key}")
            yield False
            return
        _held.ids = held | {key}
        try:
            yield True
        finally:
            _held.ids = held
            locks.unlock(handle)
    # Never unlink lock files: waiters must continue to use the same inode.


@retry_on_db_lock(base_delay=0.05, message="文档状态暂时无法确认，请重试。")
def _write_target_exists(key):
    from .models import Document
    return Document.objects.filter(pk=key).exists()


@contextmanager
def document_work(doc_id, *, blocking=True):
    """Recheck after acquiring the lock, including work queued before deletion."""
    key = str(UUID(str(doc_id)))
    nested = key in getattr(_held, "ids", ())
    acquired = False
    try:
        # Cache writes may skip a contended lock but can reenter the writer.
        with document_lock(key, blocking=blocking or nested) as acquired:
            yield acquired and _write_target_exists(key)
    finally:
        if acquired and not nested:
            # Never consume an uncommitted outbox entry (or query a transaction
            # marked for rollback). The periodic worker also retries on failure.
            transaction.on_commit(lambda: run_cleanup(key), robust=True)


def _chunk_hash(chunk):
    # Preserve positions of repeated passages without persisting deleted text.
    data = json.dumps([chunk.page_content, chunk.metadata], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def schedule(doc, *, empty_child=False, shared_name=False):
    """Record intent in the deletion transaction, before cascade removes provenance."""
    from .config import config_read_scope
    from .index_batches import text_chunk_ids
    from .models import DocumentCleanup
    from .pipeline import _document_text_chunks, _embedding_fingerprint, embedding_settings
    hashes, ids = [], set()
    # A replacement can arrive after commit but before a retry. Only a child
    # being removed entirely has its slug reserved until cleanup finishes.
    if shared_name or not empty_child:
        ids.update(doc.provenance.values_list("chunk_id", flat=True))
        if doc.md_content:
            try:
                with config_read_scope():
                    parsed, _ = _document_text_chunks(doc, doc.md_content, doc.original_name)
                    fingerprint = _embedding_fingerprint(embedding_settings())
                # IDs survive a keyword-only failure. Hashes let us recover old
                # checkpoints if Chroma still uses a different model fingerprint.
                ids.update(text_chunk_ids(parsed, doc.pk, fingerprint))
                hashes = [_chunk_hash(c) for c in parsed]
            except ValueError:
                log.warning("Could not reconstruct legacy chunks for %s", doc.pk)
    job = DocumentCleanup.objects.create(
        document_id=doc.pk, kb_slug=doc.kb.slug, source=doc.original_name, parent_id=doc.kb.parent_id,
        file_name=doc.file.name or "", empty_child=empty_child, chunk_hashes=hashes,
        chunk_ids=sorted(ids),
    )
    transaction.on_commit(lambda: run_cleanup(job.pk), robust=True)
    return job


def _rmtree(path):
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        # A child disappearing during traversal does not mean the root is gone.
        try:
            path.lstat()
        except FileNotFoundError:
            return
        raise


def _shared_indexes(job):
    """Delete only attributable IDs and check for legacy leftovers under the source lock."""
    from chromadb.errors import NotFoundError
    from langchain_core.documents import Document as Chunk
    from . import keyword_index
    from .index_batches import text_chunk_ids
    from .models import Document, DocumentCleanup
    from .pipeline import (_chroma_collection_name, _document_text_chunks, _embedding_fingerprint,
                           chroma_client, closing_chroma, embedding_settings)

    with closing_chroma(chroma_client(job.kb_slug)) as client:
        try:
            collection = client.get_collection(_chroma_collection_name(job.kb_slug), embedding_function=None)
        except NotFoundError:
            collection = None
        matches, fingerprint, owners, legacy = set(), None, {}, {}
        if collection is not None:
            include = ["metadatas", "documents"] if job.chunk_hashes else ["metadatas"]
            rows = collection.get(where={"source": job.source}, include=include)
            matches = set(rows["ids"])
            owners = {cid: (meta or {}).get("doc_id")
                      for cid, meta in zip(rows["ids"], rows.get("metadatas") or [])}
            fingerprint = (collection.metadata or {}).get("embedding_fingerprint")
            for meta, text in zip(rows.get("metadatas") or [], rows.get("documents") or []):
                if text and meta and not meta.get("doc_id"):
                    chunk = Chunk(page_content=text, metadata=meta)
                    legacy[_chunk_hash(chunk)] = chunk
        keyword_owners = keyword_index.source_owners(job.kb_slug, job.source)
        all_ids = matches | keyword_owners.keys()
        for cid, owner in keyword_owners.items():
            if owner:
                if owners.get(cid) and owners[cid] != owner:
                    raise OSError("Conflicting vector and keyword chunk owners")
                owners[cid] = owner
        ids = set(job.chunk_ids)
        ids.update(cid for cid in all_ids if cid.startswith((f"img-{job.pk}-", f"page-{job.pk}-")))
        retained, active = set(), set()
        if collection is None:
            fingerprint = _embedding_fingerprint(embedding_settings())
        for sibling in Document.objects.filter(kb__slug=job.kb_slug, original_name=job.source).select_related("kb"):
            active.add(str(sibling.pk))
            retained.update(sibling.provenance.values_list("chunk_id", flat=True))
            retained.update(cid for cid in all_ids if cid.startswith((f"img-{sibling.pk}-", f"page-{sibling.pk}-")))
            if sibling.md_content:
                try:
                    chunks, _ = _document_text_chunks(sibling, sibling.md_content, sibling.original_name)
                except ValueError:
                    # A replacement may have failed before indexing any text.
                    # Unknown leftover IDs will still block completion below.
                    continue
                retained.update(text_chunk_ids(chunks, sibling.pk, fingerprint))
                # An identical surviving passage can restore an ID for a keyword-only remnant.
                if job.chunk_hashes:
                    legacy.update((_chunk_hash(c), c) for c in chunks)
        for position, key in enumerate(job.chunk_hashes):
            if key in legacy:
                ids.update(text_chunk_ids([legacy[key]], job.pk, fingerprint, start=position))
        # Explicit UUIDs take precedence over any historical checkpoint. A
        # different retired owner's rows must wait for that owner's own job.
        for cid, owner in owners.items():
            if owner:
                ids.discard(cid)
                retained.discard(cid)
                if owner == str(job.pk):
                    ids.add(cid)
                elif owner in active:
                    retained.add(cid)
        # Several deleted siblings may be awaiting separate retries. Make progress
        # on each known ID before classifying the remaining IDs as ambiguous.
        ids.discard("")  # Empty legacy IDs can be shared across unrelated files.
        ids.difference_update(retained)
        ids.intersection_update(all_ids)
        if ids != set(job.chunk_ids):
            # Persist ownership before deleting a vector. Its keyword row may need a later retry.
            DocumentCleanup.objects.filter(pk=job.pk).update(chunk_ids=sorted(ids))
        if collection is not None:
            batch = sorted(ids & matches)
            for start in range(0, len(batch), 256):
                collection.delete(ids=batch[start:start + 256])
        if ids:
            keyword_index.delete_ids(job.kb_slug, ids)
        if all_ids - ids - retained:
            raise OSError("Legacy same-name chunk identities are ambiguous; rebuild this source's index")


def _checkpoint_keyword_ids(job):
    """Save otherwise unidentifiable leftovers while no namesake can write."""
    from . import keyword_index
    from .models import DocumentCleanup
    try:
        rows = keyword_index.source_owners(job.kb_slug, job.source)
        remaining = {cid for cid, owner in rows.items() if cid and not owner}
        if remaining.difference(job.chunk_ids):
            DocumentCleanup.objects.filter(pk=job.pk).update(chunk_ids=sorted(remaining.union(job.chunk_ids)))
    except Exception:
        # Keep the original deletion error and retry even when reads also fail.
        log.warning("Could not checkpoint pending keyword IDs for %s", job.pk, exc_info=True)


def _clean_indexes(job):
    from . import folder_vectors, sharepoint_sync
    from .models import Document, DocumentCleanup

    # Check ownership *after* acquiring the writer lock. An upload of the same
    # name may have finished while a delayed job waited for a Windows handle.
    with folder_vectors.source_write(job.kb_slug, blocking=False):
        siblings = Document.objects.filter(kb__slug=job.kb_slug)
        if siblings.filter(original_name=job.source).exists():
            _shared_indexes(job)
        else:
            empty = job.empty_child and not siblings.exists()
            try:
                if sharepoint_sync._clean_indexes(job.kb_slug, job.source, empty) is False:
                    raise OSError("Index deletion failed")
            except Exception:
                # Chroma may already be gone, along with its model fingerprint.
                # With no namesake and the writer lock held, leftover keyword
                # IDs still belong to the retired source, even on legacy DBs.
                if not empty:
                    _checkpoint_keyword_ids(job)
                raise
    DocumentCleanup.objects.filter(pk=job.pk).update(index_cleaned=True, chunk_hashes=[], chunk_ids=[])


def _remove_original(job):
    from .models import Document, DocumentCleanup
    # Legacy uploads can share their storage name even across libraries.
    if not Document.objects.filter(file=job.file_name).exists():
        Document._meta.get_field("file").storage.delete(job.file_name)
    DocumentCleanup.objects.filter(pk=job.pk).update(file_name="")


def _clean(job):
    from . import folder_vectors
    from .models import KnowledgeBase
    from .pipeline import doc_image_dir
    from .provenance import _meta_dir

    # A locked file must not prevent removal of other artifacts, and a
    # projection failure must not cause a completed index purge to run again.
    failures = []
    def attempt(label, action, *args, **kwargs):
        try:
            action(*args, **kwargs)
        except Exception as exc:
            failures.append(f"{label}: {type(exc).__name__} {exc}")
            log.warning("Cleanup pending for %s (%s)", job.pk, label, exc_info=True)

    if not job.index_cleaned:
        attempt("indexes", _clean_indexes, job)
    if job.parent_id is not None:
        attempt("folder", folder_vectors.discard, job.parent_id, job.kb_slug, blocking=False)
    if job.file_name:
        attempt("original", _remove_original, job)
    attempt("images", _rmtree, doc_image_dir(job.pk))
    attempt("metadata", _rmtree, _meta_dir(job.pk))
    if job.empty_child and not KnowledgeBase.objects.filter(slug=job.kb_slug).exists():
        attempt("markdown", _rmtree, Path(settings.MD_ROOT) / job.kb_slug)
    return failures


def run_cleanup(doc_id):
    """A fault in one outbox entry must not abort the worker or another deletion."""
    from .models import Document, DocumentCleanup
    pending = DocumentCleanup.objects.filter(pk=doc_id, completed_at__isnull=True)
    try:
        if not pending.exists():
            return False
        with document_lock(doc_id, blocking=False) as acquired:
            if not acquired:
                pending.update(next_attempt_at=timezone.now() + timedelta(seconds=3))
                return False
            job = pending.first()
            if not job or Document.objects.filter(pk=doc_id).exists():
                return False
            failures = _clean(job)
            if failures:
                pending.update(attempts=F("attempts") + 1, last_error=" / ".join(failures)[:2000],
                               next_attempt_at=timezone.now() + timedelta(seconds=min(300, 3 * 2 ** min(job.attempts, 7))))
                return False
            pending.update(completed_at=timezone.now(), attempts=F("attempts") + 1,
                           last_error="", file_name="", chunk_hashes=[], chunk_ids=[])
            return True
    except Exception as exc:
        log.exception("Could not process document cleanup %s", doc_id)
        try:
            pending.update(attempts=F("attempts") + 1, last_error=str(exc)[:2000],
                           next_attempt_at=timezone.now() + timedelta(seconds=30))
        except Exception:
            log.exception("Could not record retry for %s", doc_id)
        return False


def drain(*, limit=20):
    from .models import DocumentCleanup
    ids = list(DocumentCleanup.objects.filter(completed_at__isnull=True, next_attempt_at__lte=timezone.now())
               .order_by("next_attempt_at").values_list("pk", flat=True)[:limit])
    return sum(run_cleanup(pk) for pk in ids)
