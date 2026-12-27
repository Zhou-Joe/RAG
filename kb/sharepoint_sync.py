"""Durable folder scans. Publish a new file version only after indexing succeeds."""
import hashlib
import logging
import uuid
from datetime import timedelta
from threading import BoundedSemaphore, Thread

from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.utils import timezone

from . import access
from .db_retry import retry_on_db_lock
from .models import DescriptionState
from .models import Document, KnowledgeBase, SharePointFile, SharePointRun, SharePointSource, KbTracker, TrackerRow
from .sharepoint_client import SHARE, FolderClient, FolderError, WorkflowUnavailable, selected, selection
from .sharepoint_entra import runtime_config
from .tracker_evidence import compact_field_sources

logger = logging.getLogger(__name__)
LEASE_TIME = timedelta(minutes=5)
# Files in a row that fail to read before a scan gives up on the workflow.
STOP_AFTER_FAILURES = 10
_interactive_slots = BoundedSemaphore(2)
BUSY = (Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING)


class RoundStopped(FolderError):
    """This round no longer holds the lease: the owner paused it, or a later round took over."""


def can_configure(user, kb):
    return (kb.parent_id is None and kb.purpose == KnowledgeBase.Purpose.SHAREPOINT
            and kb.created_by_id == getattr(user, "pk", None) and access.can_manage_kb(user, kb))


def available(now):
    return Q(lease__isnull=True) | Q(lease_until__lte=now)


def _claim(source_id, *, browser_connection=None):
    now, token = timezone.now(), uuid.uuid4()
    with transaction.atomic():
        due = SharePointSource.objects.filter(available(now), pk=source_id, next_run_at__lte=now)
        # Only the browser that holds the granted directory can start this scan.
        if browser_connection is None:
            due = due.exclude(provider="local")
        else:
            due = due.filter(provider="local", connection=browser_connection)
        if not due.update(lease=token, lease_until=now + LEASE_TIME):
            return None
        source = SharePointSource.objects.select_related("kb__created_by").get(pk=source_id)
        source.runs.filter(status="running").update(status="failed", finished_at=now,
                                                   error="上次同步中断，已重新扫描。")
        return SharePointRun.objects.create(pk=token, source=source, trigger=source.requested or "schedule")


def _fence(run):
    now = timezone.now()
    held = SharePointSource.objects.filter(pk=run.source_id, lease=run.pk)
    if not held.filter(lease_until__gt=now).update(lease_until=now + LEASE_TIME):
        # An expired lease is still this round's until another claims it. A missing one is not.
        if not held.exists():
            raise RoundStopped("本轮同步已停止。")
        raise FolderError("同步已由另一轮任务接管。")


def _wake_document(pk):
    from .pipeline import process_document_async
    transaction.on_commit(lambda: process_document_async(pk), robust=True)


def _clean_indexes(slug, name, empty):
    from . import keyword_index
    from .retriever import delete_doc_vectors, reset_kb_collection
    if empty:
        keywords = keyword_index.delete_kb(slug)
        reset_kb_collection(slug)
        if keywords is False:
            raise OSError("Keyword index cleanup failed")
    else:
        if delete_doc_vectors(slug, name) is False:
            raise OSError("Vector or keyword index cleanup failed")


def _discard(doc):
    """Each synchronized revision has its own index namespace, even when names match."""
    kb = doc.kb
    from .document_cleanup import schedule
    others = kb.documents.exclude(pk=doc.pk)
    empty = kb.parent_id is not None and not others.exists()
    schedule(doc, empty_child=empty, shared_name=not empty and others.filter(original_name=doc.original_name).exists())
    doc.delete()
    empty = kb.parent_id is not None and not kb.documents.exists()
    if empty:
        kb.delete()


@retry_on_db_lock()
@transaction.atomic
def exclude_folder_file(folder, remote_id, user):
    """Keep a local exclusion by remote identity, including when a replacement is already staged."""
    item = SharePointFile.objects.select_for_update().filter(source__kb=folder, remote_id=remote_id).first()
    if not item or item.excluded_name:
        return None
    revisions = Document.objects.select_related("kb__parent").in_bulk([item.current_id, item.pending_id])
    if not revisions:
        return None
    if any(not access.can_manage_kb(user, revision.kb) for revision in revisions.values()):
        raise PermissionDenied
    item.paused = False
    item.excluded_name = revisions[item.current_id or item.pending_id].original_name
    item.current = item.pending = None
    item.current_version = item.pending_version = ""
    item.save(update_fields=["paused", "excluded_name", "current", "pending", "current_version", "pending_version"])
    for revision in revisions.values():
        _discard(revision)
    return item.excluded_name


def clean_interrupted_revision(doc):
    """Remove late private scratch files. Only the durable worker may delete shared indices."""
    uploaded = getattr(doc, "file", None)
    if not uploaded or not uploaded.name.startswith("documents/sharepoint/"):
        return
    if not Document.objects.filter(pk=doc.pk).exists():
        from .document_cleanup import _rmtree
        from .pipeline import doc_image_dir
        from .provenance import _meta_dir
        for directory in (doc_image_dir(doc.pk), _meta_dir(doc.pk)):
            try:
                _rmtree(directory)
            except OSError:
                logger.warning("Deferred removal of late artifacts for %s", doc.pk, exc_info=True)


def publish(doc):
    """Called inside the indexing transaction; pending failures leave the old version live."""
    if doc.kb.purpose != KnowledgeBase.Purpose.SHAREPOINT:
        return
    item = SharePointFile.objects.select_for_update(of=("self",)).select_related("current__kb").filter(pending=doc).first()
    if item is None:
        return
    if item.paused:
        from .pipeline import SpreadsheetModeChanged
        raise SpreadsheetModeChanged
    previous = [item.current] if item.current_id else []
    if doc.file_type == "txt" and item.source.provider == "outlook":
        from .outlook_threads import originals_to_replace
        for original in originals_to_replace(item, doc):
            previous.extend(rev for rev in (original.current, original.pending) if rev)
            original.delete()
    item.current, item.current_version = doc, item.pending_version
    item.pending, item.pending_version = None, ""
    item.save(update_fields=["current", "current_version", "pending", "pending_version"])
    for old in previous:
        if old.description_state == DescriptionState.MANUAL and doc.description_state != DescriptionState.MANUAL:
            Document.objects.filter(pk=doc.pk).exclude(description_state=DescriptionState.MANUAL).update(
                description=old.description, description_state=DescriptionState.MANUAL)
        from .descriptions import transfer_batch_request
        transfer_batch_request(old, doc)
        from .tracker_reference_config import replace_document
        replace_document(old, doc)
        from . import digest_documents
        digest_documents.replace_document(item.source.kb_id, old, doc)
        _transfer_tracker_records(old, doc)
        from .tracker_sheet_ingestion import transfer
        transfer(old, doc)
        _discard(old)
    if previous and doc.tracker_item_id and doc.file_type == "txt" and doc.thread_messages.exists():
        TrackerRow.objects.get_or_create(tracker_id=doc.tracker_item.tracker_id, item_id=doc.tracker_item_id)


def _transfer_tracker_records(old, doc):
    # The index and original file are revision-specific, the user's record is not.
    if not KbTracker.objects.filter(kb=doc.kb).exists():
        KbTracker.objects.filter(kb=old.kb).update(kb=doc.kb)
    # The new workbook imports its own sheet positions. Only user records follow the source.
    rows = TrackerRow.objects.filter(document=old, source_row__isnull=True)
    if old.tracker_item_id:
        Document.objects.filter(pk=doc.pk).update(tracker_item_id=old.tracker_item_id)
        doc.tracker_item_id = old.tracker_item_id
        rows = rows | TrackerRow.objects.filter(item_id=old.tracker_item_id)
        # Deleting the retired revision should not invoke the source removal
        # workflow for a group we just retained.
        Document.objects.filter(pk=old.pk).update(tracker_item=None)
        old.tracker_item_id = None
    for row in rows.select_for_update().select_related("tracker"):
        if row.document_id == old.pk:
            row.document = doc
        row.field_sources = compact_field_sources(row, row.field_sources)
        row.proposed_values = {}
        row.proposed_sources = {}
        row.error = ""
        # A remote revision must not finish an explicit append while tracking is paused.
        needs_extraction = row.append_requested_at is not None or (row.tracker.enabled and row.tracker.fields)
        row.status = TrackerRow.Status.PENDING if needs_extraction else TrackerRow.Status.DONE
        row.save(update_fields=["document", "field_sources", "proposed_values", "proposed_sources",
                                "status", "error", "updated_at"])


def _existing(item, version, *, thread=False):
    if not item:
        return None
    if item.excluded_name or item.paused:
        return "excluded"
    if item.pending_id:
        if version and item.pending_version == version:
            if item.pending.status == Document.Status.FAILED:
                Document.objects.filter(pk=item.pending_id, status=Document.Status.FAILED).update(
                    status=Document.Status.PENDING, error_msg="", stage_detail="等待重试")
                _wake_document(item.pending_id)
                return "retried"
            return "unchanged"
        if item.pending.status in BUSY:
            # A later Outlook page may extend the report before the queue claims it.
            # Lock the same row that _save_stage checks before starting the reader.
            if not (thread and item.pending.status == Document.Status.PENDING and
                    Document.objects.select_for_update().filter(pk=item.pending_id, status=Document.Status.PENDING).exists()):
                return "waiting"
    if version and item.current_id and item.current_version == version:
        if item.pending_id:
            _discard(item.pending)
            item.pending, item.pending_version = None, ""
            item.save(update_fields=["pending", "pending_version"])
        return "unchanged"
    return None


def _mapping(run, file):
    return SharePointFile.objects.select_for_update(of=("self",)).select_related("pending__kb").filter(source_id=run.source_id, remote_id=file.key).first()


def _attach_mail_documents(kb, file, new_ids):
    """A new source invalidates any running extraction, never its accepted values."""
    tracker = KbTracker.objects.select_for_update().get(kb=kb)
    group, _ = tracker.items.get_or_create(outlook_key=file.group_key, defaults={"name": file.group_name})
    Document.objects.filter(pk__in=new_ids).update(tracker_item=group)
    # Recreate a deleted tracker row only when genuinely new material arrives.
    tracker.rows.update_or_create(item=group, defaults={
        "status": TrackerRow.Status.PENDING, "error": "", "proposed_values": {}, "proposed_sources": {},
    })


def _stage(run, client, file, *, has_pending, group_uploads=None, thread_messages=None):
    from .views import _create_manual_document
    if has_pending or SharePointFile.objects.filter(source_id=run.source_id, remote_id=file.key, paused=True).exists():
        with transaction.atomic():
            _fence(run)
            action = _existing(_mapping(run, file), file.version, thread=bool(thread_messages))
            if action:
                return action
    # Pausing takes the lease back. A round that lost it downloads nothing more.
    if not SharePointSource.objects.filter(pk=run.source_id, lease=run.pk).exists():
        raise RoundStopped("本轮同步已停止。")
    raw = client.content(file)
    version = file.version or hashlib.sha256(file.name.encode() + b"\0" + raw).hexdigest()
    saved_file = None
    try:
        with transaction.atomic():
            _fence(run)
            item = _mapping(run, file)
            action = _existing(item, version, thread=bool(thread_messages))
            if action:
                return action
            if item is None:
                item = SharePointFile(source_id=run.source_id, remote_id=file.key)
            previous = item.pending if item.pending_id else item.current
            sheet_mode = previous.spreadsheet_mode if previous and previous.is_spreadsheet else ""
            kb = run.source.kb
            revision = uuid.uuid4().hex
            upload = ContentFile(raw, name=f"sharepoint/{revision}/{file.name}")
            doc = _create_manual_document(kb, upload, kb.created_by, child_slug="spfile-" + revision,
                                          spreadsheet_mode=sheet_mode)
            saved_file = doc.file
            consolidating = False
            if thread_messages:
                from .models import OutlookThreadMessage
                for message in thread_messages:
                    message.document = doc
                OutlookThreadMessage.objects.bulk_create(thread_messages)
                consolidating = any(message.legacy_id for message in thread_messages)
            replacing = bool(item.current_id or (thread_messages and item.pending_id) or consolidating)
            if item.pending_id:
                if thread_messages and item.pending.tracker_item_id:
                    _transfer_tracker_records(item.pending, doc)
                _discard(item.pending)
            item.pending, item.pending_version = doc, version
            item.save()
            _wake_document(doc.pk)
            if group_uploads is not None:
                group_uploads.append((doc, not item.current_id and not consolidating))
            return "updated" if replacing else "created"
    except Exception:
        if saved_file:
            saved_file.delete(save=False)
        raise


def _stage_mail_group(run, client, members, counts):
    """Publish a conversation's pending sources together, before indexing can start."""
    from collections import Counter
    uploads, outcomes = [], Counter()
    error = ""
    try:
        with transaction.atomic():
            bodies = [file for file, _ in members if file.thread_received is not None]
            for file, pending in members:
                try:
                    messages = None
                    if file.thread_received is not None:
                        if file is not bodies[0]:
                            continue
                        from .outlook_threads import thread_report
                        file, messages = thread_report(run.source, bodies)
                        if file is None:
                            outcomes["excluded"] += 1
                            continue
                        pending = False  # The combined file has its own mapping, checked inside _stage.
                    outcome = _stage(run, client, file, has_pending=pending, group_uploads=uploads,
                                     thread_messages=messages)
                except FolderError as exc:
                    # Keep other readable material and leave the checkpoint in place for retry.
                    if isinstance(exc, (WorkflowUnavailable, RoundStopped)):
                        raise
                    outcomes["failed"] += 1
                    error = error or str(exc)
                else:
                    outcomes[outcome] += 1
            # Replacements inherit membership only after successful publication.
            new_ids = [doc.pk for doc, fresh in uploads if fresh]
            if new_ids:
                _attach_mail_documents(run.source.kb, members[0][0], new_ids)
    except Exception:
        # File storage is not transactional. Never remove a committed upload if
        # a post-commit worker failed to start.
        for doc, _ in uploads:
            if not Document.objects.filter(pk=doc.pk).exists():
                doc.file.delete(save=False)
        raise
    for outcome, number in outcomes.items():
        counts[outcome] += number
    return error


def _remove_missing(run, seen, counts):
    # Compare only entries managed by this source; a manual upload has no such row.
    keys = set(run.source.files.filter(excluded_name="", paused=False).values_list("remote_id", flat=True)) - seen
    for key in keys:
        with transaction.atomic():
            _fence(run)
            item = run.source.files.select_for_update(of=("self",)).select_related("pending__kb", "current__kb").filter(remote_id=key).first()
            if item is None or item.excluded_name or item.paused:
                continue
            if item.pending_id and item.pending.status in BUSY:
                counts["waiting"] += 1
                continue
            if item.pending_id:
                _discard(item.pending)
            if item.current_id:
                _discard(item.current)
            item.delete()
            counts["removed"] += 1


def _process_batch(run, client, files, counts, checkpoint, missing=""):
    source = run.source
    mailbox = source.provider == "outlook"
    error = missing  # An incomplete listing never counts as files removed remotely.
    only = selection(client.config)
    cap = client.config.get("cap")
    cap = cap if type(cap) is int and cap > 0 else 0
    records = source.files.all()
    if mailbox:
        # A bounded email search is never a full inventory of this library.
        records = records.filter(remote_id__in=files.keys())
    versions = {key: (current, version, pending, staged, excluded or paused) for key, current, version, pending, staged, excluded, paused in
                records.values_list("remote_id", "current_id", "current_version", "pending_id", "pending_version",
                                         "excluded_name", "paused")}

    def outstanding(file):
        """Left for a later run: in scope, not excluded and no copy of this version staged or indexed.
        Mirrors the checks the loop makes before it reads a file."""
        current, version, pending, staged, excluded = versions.get(file.key, (None, "", None, "", ""))
        return (file.supported and selected(file, only) and not excluded
                and not (current and not pending and file.version and file.version == version)
                and not (pending and file.version and file.version == staged))

    streak, first_failure = 0, ""
    groups = {}
    order = list(files.values())
    for index, file in enumerate(order):
        if not file.supported:
            counts["skipped"] += 1
            continue
        # The listing is still read in full; only the chosen files are downloaded. A file that
        # drops out of the selection keeps its synced copy: it was seen, not removed remotely.
        if not selected(file, only):
            counts["unselected"] += 1
            continue
        checkpoint()
        current, version, pending, _, excluded = versions.get(file.key, (None, "", None, "", ""))
        if excluded:
            counts["excluded"] += 1
            continue
        if current and not pending and file.version and file.version == version and not (
                mailbox and file.thread_received is not None):
            counts["unchanged"] += 1
            continue
        if mailbox and file.group_key:
            groups.setdefault(file.group_key, []).append((file, bool(pending)))
            continue
        try:
            counts[_stage(run, client, file, has_pending=bool(pending))] += 1
            streak, first_failure = 0, ""
        except FolderError as exc:
            # A round that lost its lease ends here. That is not one file's failure.
            if isinstance(exc, RoundStopped):
                raise
            counts["failed"] += 1
            if not error:
                error = str(exc) if mailbox else f"{file.name} · {exc}"
            # A bad file need not prevent independent files from being imported.
            # Access failures apply to the endpoint, so avoid hammering the tenant.
            if isinstance(exc, WorkflowUnavailable):
                break
            # Ten unreadable files in a row means the content path itself is broken: a workflow
            # that lists the library but fails every read. Stop with the cause instead of spending
            # hours on the remaining files. A file rejected locally for its size never reached it.
            if file.size is None or file.size <= file.max_bytes:
                streak, first_failure = streak + 1, first_failure or error
                if streak >= STOP_AFTER_FAILURES:
                    error = f"连续 {streak} 个文件读取失败，已停止本轮：{first_failure}"
                    break
        # A limit is a budget for downloads, taken in listing order; a file that failed to read
        # has not been imported, so it spends none of it. The rest wait for the next run. The
        # listing was read in full, so mirror removal below still compares against every file.
        if cap and counts["created"] + counts["updated"] >= cap:
            counts["remaining"] = sum(1 for later in order[index + 1:] if outstanding(later))
            break
    for members in groups.values():
        checkpoint()
        group_error = _stage_mail_group(run, client, members, counts)
        error = error or group_error
    if not mailbox and source.mirror_deletes and not error:
        _remove_missing(run, set(files), counts)
    return error


def execute(source_id):
    run = _claim(source_id)
    if run is None:
        return None
    counts = dict.fromkeys(("created", "updated", "unchanged", "retried", "waiting", "skipped", "unselected", "excluded", "removed", "failed"), 0)
    error = ""
    try:
        source = run.source
        if not can_configure(source.kb.created_by, source.kb):
            raise FolderError("知识库所有者已失去管理权限，请检查账号状态。")
        renew_at = source.lease_until - 2 * LEASE_TIME / 3

        def checkpoint():
            nonlocal renew_at
            now = timezone.now()
            if now >= renew_at:
                _fence(run)
                renew_at = now + LEASE_TIME / 3

        config = runtime_config(source)
        if source.provider == "outlook":
            from .outlook_client import OutlookClient
            client = OutlookClient(config, source.auth_mode, kb_id=source.kb_id)
            counts["messages"] = 0
            for files in client.batches(run.started_at, run.trigger == "manual", checkpoint):
                counts["messages"] = client.messages
                batch_error = _process_batch(run, client, files, counts, checkpoint)
                # Partial progress is visible while subsequent attachments download.
                # Only the final successful run may advance the mailbox checkpoint.
                if files:
                    SharePointRun.objects.filter(pk=run.pk, status="running", source__lease=run.pk).update(counts=counts)
                if batch_error:
                    error = batch_error
                    break
                del files
        elif source.provider == SHARE:
            from .share_client import ShareClient
            client = ShareClient(config)
            try:
                files = client.listing(source.provider, source.folder, checkpoint)
                # A subfolder nobody could read may still hold its files, so nothing is removed this round.
                error = _process_batch(run, client, files, counts, checkpoint, missing=client.notice())
            finally:
                client.close()
        else:
            client = FolderClient(config, source.auth_mode)
            files = client.listing(source.provider, source.folder, checkpoint)
            error = _process_batch(run, client, files, counts, checkpoint)
    except RoundStopped as exc:
        # Pausing or a later round has closed this run with its own reason. Keep that reason and
        # add what this round imported until it noticed. The lease is not ours to release.
        if not SharePointRun.objects.filter(pk=run.pk, status="running").update(
                finished_at=timezone.now(), status="failed", counts=counts, error=str(exc)):
            SharePointRun.objects.filter(pk=run.pk).update(counts=counts)
        run.refresh_from_db()
        return run
    except FolderError as exc:
        error = str(exc)
    except Exception:
        logger.exception("Microsoft 365 sync failed for run %s", run.pk)
        error = "同步未完成，请查看服务器日志并重试。"
    now = timezone.now()
    with transaction.atomic():
        source = run.source
        checkpoint_fields = {}
        if source.provider == "outlook" and not error and not counts["waiting"]:
            # Never persist runtime_config: it also contains the owner's decrypted credentials.
            from .sharepoint_client import pack, unpack
            stored = unpack(source)
            stored["outlook_since"] = run.started_at.isoformat()
            checkpoint_fields["connection"] = pack(stored)
        if SharePointSource.objects.filter(pk=source_id, lease=run.pk).update(
                **checkpoint_fields, lease=None, lease_until=None, requested="",
                next_run_at=now + timedelta(minutes=source.interval_minutes) if source.enabled else None):
            run.finished_at, run.status, run.counts, run.error = now, "failed" if error else "done", counts, error
            run.save(update_fields=["finished_at", "status", "counts", "error"])
    return run


def run_due():
    due = (SharePointSource.objects.filter(available(timezone.now()), next_run_at__lte=timezone.now())
           .exclude(provider="local")
           .exclude(entra_owner__isnull=False, entra_owner__personal_entra_connection__isnull=True))
    return [run for pk in list(due.order_by("next_run_at").values_list("pk", flat=True))
            if (run := execute(pk)) is not None]


def wake(source_id):
    """Start promptly after an interactive request; the scheduler can recover the same job."""
    if not _interactive_slots.acquire(blocking=False):
        return  # Already persisted; the scheduler will pick up this request.

    def worker():
        close_old_connections()
        try:
            execute(source_id)
        except Exception:
            logger.exception("Could not start SharePoint sync for source %s", source_id)
        finally:
            close_old_connections()
            _interactive_slots.release()
    try:
        Thread(target=worker, name="sharepoint-folder-sync", daemon=True).start()
    except RuntimeError:
        _interactive_slots.release()
        raise


def watch_folders(stop, interval):
    # Keep folder downloads off the deadline-sensitive report loop. Starting both
    # server schedulers is safe because they compete for the same database lease.
    def loop():
        while not stop.wait(interval):
            try:
                close_old_connections()
                run_due()
            except Exception:
                logger.exception("SharePoint scheduler tick failed")
            finally:
                close_old_connections()
    thread = Thread(target=loop, name="sharepoint-scheduler", daemon=True)
    thread.start()
    return thread
