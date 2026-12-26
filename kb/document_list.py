"""Group the Documents list by tracker item while retaining each original reader."""
from collections import Counter
from dataclasses import dataclass

from django.db.models import Case, Exists, OuterRef, Q, Subquery, When
from django.db.models.fields.json import KeyTransform

from .active_fields import visible_fields
from .ingestion import document_progress
from .descriptions import ACTIVE as DESCRIPTION_ACTIVE, short_sentence
from .models import Document, KnowledgeBase, TrackerRow
from .tracker_items import library_items, visible_items


@dataclass
class DocumentEntry:
    key: str
    record_name: str | None
    sources: list[Document]
    tracker_description: str = ""
    tracker_pending: bool = False
    append_name: str | None = None
    append_status: str = ""

    @property
    def described_sources(self):
        return [doc for doc in self.sources if doc.description.strip()]

    @property
    def opening_source(self):
        return next((doc for doc in self.sources if doc.status == Document.Status.COMPLETED), self.sources[0])

    @property
    def completed(self):
        return sum(doc.status == Document.Status.COMPLETED for doc in self.sources)

    @property
    def disabled(self):
        return sum(doc.status == Document.Status.DISABLED for doc in self.sources)

    @property
    def failed(self):
        return sum(doc.status == Document.Status.FAILED for doc in self.sources)

    @property
    def processing(self):
        return any(doc.status in (Document.Status.PENDING, Document.Status.OCR, Document.Status.INDEXING)
                   for doc in self.sources)


def with_folder_identity(files, kb):
    if kb.purpose != KnowledgeBase.Purpose.SHAREPOINT:
        return files
    from .models import SharePointFile
    linked = SharePointFile.objects.filter(Q(current_id=OuterRef("pk")) | Q(pending_id=OuterRef("pk")),
                                           source__kb_id=kb.parent_id or kb.pk)
    return files.annotate(folder_file=Subquery(linked.values("remote_id")[:1]))


def _with_retry_state(files, kb):
    if kb.purpose == KnowledgeBase.Purpose.SHAREPOINT:
        from .document_controls import retryable_revisions
        # Avoid a second provider lookup for every successful file in a large mailbox.
        files = files.annotate(retryable_revision=Case(
            When(status=Document.Status.FAILED, then=Exists(retryable_revisions(kb, OuterRef("pk")))),
            default=False,
        ))
    return files


def _listing_files(scope, kb):
    files = with_folder_identity(scope.select_related("kb__parent").defer("html_content"), kb)
    return files if kb.purpose == KnowledgeBase.Purpose.GALLERY else files.defer("md_content")


def _add_tracker_descriptions(kb, scope, entries):
    if kb.table_query or not entries:
        return
    tracker = getattr(kb, "tracker", None)
    if not tracker or not tracker.enabled:
        return
    labels = [name for name in visible_fields(kb, tracker) if name.strip().casefold() in {
        "描述", "摘要", "概述", "记录描述", "记录摘要", "内容摘要", "description", "summary", "record description", "record summary"}]
    if not labels and not any(entry.sources[0].tracker_item_id for entry in entries.values()):
        return
    # An item summary can describe every attachment. Use it only when all members are visible.
    rows = tracker.rows.filter(Q(document__in=scope, document__tracker_item__isnull=True) | visible_items(scope),
                               source_row__isnull=True, feed__isnull=True, report_number=0)
    from .tracker_items import active_record_rows
    rows = active_record_rows(rows)
    if not labels:
        rows = rows.filter(append_requested_at__isnull=False)
    by_item = {entry.sources[0].tracker_item_id: entry for entry in entries.values()}
    for doc_id, item_id, state, appended, *values in rows.order_by().values_list(
            "document_id", "item_id", "status", "append_requested_at",
            *(KeyTransform(label, "values") for label in labels)):
        entry = by_item.get(item_id) if item_id else entries.get(str(doc_id))
        if entry:
            if appended and state in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING, TrackerRow.Status.FAILED):
                entry.append_status = state
            entry.tracker_pending = bool(labels) and state in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING)
            if state in (TrackerRow.Status.DONE, TrackerRow.Status.PROPOSED):
                value = next((v for v in values if isinstance(v, str) and v.strip()), "")
                entry.tracker_description = short_sentence(value)


def document_entries(kb, scope, *, metadata_only=False, manager=None, grouping_only=False):
    files = (scope.only("pk", "tracker_item_id", "kb_id", "updated_at", "status", "description_state") if metadata_only
             else _listing_files(scope, kb))
    if manager is not None:
        files = _with_retry_state(files, kb)
    files = list(files.order_by("-created_at", "-pk"))
    counts = Counter(doc.tracker_item_id for doc in files if doc.tracker_item_id)
    candidates = [pk for pk, count in counts.items() if count > 1]
    names = dict(library_items(kb, scope).filter(pk__in=candidates).values_list("pk", "name")) if candidates else {}
    entries = {}
    for doc in files:
        name = names.get(doc.tracker_item_id)
        key = f"record-{doc.tracker_item_id}" if name is not None else str(doc.pk)
        if key not in entries:
            entries[key] = DocumentEntry(key, name, [])
        entries[key].sources.append(doc)
        if not metadata_only:
            doc.list_progress = document_progress(doc)
    # Entries follow the newest upload; the reader and its controls follow upload order.
    for entry in entries.values():
        entry.sources.reverse()
    if grouping_only:
        return entries
    if manager is not None and entries:
        from .tracker_items import appendable_documents, supports_item_uploads
        if supports_item_uploads(kb):
            # A one-file Outlook thread looks like a plain document but retains its thread name.
            # Keep this independent of the presence of summary fields and of tracker activation.
            targets = dict(appendable_documents(kb, scope, manager).order_by().values_list("pk", "tracker_item__name"))
            for entry in entries.values():
                first = entry.sources[0].pk
                if first in targets:
                    entry.append_name = targets[first] or ""
    _add_tracker_descriptions(kb, scope, entries)
    return entries


def entry_versions(entries, feed_owned_child_ids, can_manage):
    return {
        key: (entry.record_name, entry.tracker_description, entry.tracker_pending, entry.append_name,
              entry.append_status, can_manage, tuple(
            (doc.pk, doc.updated_at, doc.status, doc.kb_id in feed_owned_child_ids,
             getattr(doc, "retryable_revision", False)) for doc in entry.sources
        )) for key, entry in entries.items()
    }


def list_needs_poll(kb, entries):
    return kb.description_state in DESCRIPTION_ACTIVE or any(
        entry.processing or entry.tracker_pending or entry.append_status in (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING)
        or any(doc.description_state in DESCRIPTION_ACTIVE for doc in entry.sources)
        for entry in entries.values())


def load_updated_entries(kb, scope, entries):
    ids = [doc.pk for entry in entries for doc in entry.sources]
    files = _with_retry_state(_listing_files(scope, kb), kb).in_bulk(ids)
    for doc in files.values():
        doc.list_progress = document_progress(doc)
    for entry in entries:
        if all(doc.pk in files for doc in entry.sources):
            entry.sources = [files[doc.pk] for doc in entry.sources]
            yield entry
