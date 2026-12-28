"""Multi-document items in a manual tracksheet."""
import hashlib
import json
import uuid
from pathlib import Path

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, TextField, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from .models import Document, KbTracker, TrackerItem, TrackerRow


class TrackerUnavailable(ValueError):
    """The KB no longer accepts grouped document uploads."""


status_filters = {
    "all": tuple(TrackerRow.Status.values),
    "proposed": (TrackerRow.Status.PROPOSED,),
    "failed": (TrackerRow.Status.FAILED,),
    "processing": (TrackerRow.Status.PENDING, TrackerRow.Status.RUNNING),
    "done": (TrackerRow.Status.DONE,),
}


def status_summary(rows, *, state="status", stamp="updated_at"):
    from django.db.models import Count, Max
    from hashlib import blake2s
    buckets = list(rows.values_list(state).annotate(count=Count("pk"), latest=Max(stamp)).order_by(state))
    by_status = {status: count for status, count, _ in buckets}
    counts = {key: sum(by_status.get(status, 0) for status in statuses)
              for key, statuses in status_filters.items()}
    revision = blake2s(repr(buckets).encode(), digest_size=12).hexdigest()
    return counts, revision


def item_name_expression():
    from django.db.models import Case, Value, When
    from django.db.models.functions import Cast, Concat
    return Case(When(report_number__gt=0, then=Concat("document__original_name", Value(" · 报告 "),
                                                       Cast("report_number", TextField()), output_field=TextField())),
                default=Coalesce("item__name", "document__original_name"), output_field=TextField())


def _visible_members(visible_docs, item_key):
    # Aggregated values may come from any member. A hidden source hides the whole item.
    members = Document.objects.filter(tracker_item_id=OuterRef(item_key))
    return Exists(members) & ~Exists(members.exclude(pk__in=visible_docs.values("pk")))


def project_items(docs):
    from .archive import readable_projects
    projects = readable_projects(docs.filter(status=Document.Status.COMPLETED))
    return TrackerItem.objects.filter(tracker__enabled=True, project__in=projects,
                                      project__records__isnull=False).order_by().values("pk")


def active_record_rows(rows, joined=True, *, project_docs=None):
    """Rows whose own document and whose set of materials are not disabled.

    joined=False gives the same rows without joining the documents, so counting them reads an index alone.
    """
    disabled = Document.objects.filter(status=Document.Status.DISABLED)
    hidden = disabled.filter(tracker_item__isnull=False)
    own = (Q(document__status=Document.Status.DISABLED) if joined else
           Q(document_id__in=disabled.values("pk")))
    # Only the project projection is published while the register owns the table.
    # Turning it off restores the original manual records and upload groups.
    registered = KbTracker.objects.filter(kb__archive_policy__registry=True).values("pk")
    projects = TrackerItem.objects.filter(project__isnull=False).values("pk")
    project_docs = Document.objects.all() if project_docs is None else project_docs
    mode = Q(tracker_id__in=registered)
    return (rows.filter((mode & Q(item_id__in=project_items(project_docs))) |
                        (~mode & ~Q(item_id__in=projects)))
            .exclude(own).exclude(item_id__in=hidden.values("tracker_item_id")))


def rows_in_libraries(rows, libraries, joined=True):
    rows = active_record_rows(rows, joined=joined, project_docs=Document.objects.filter(kb__in=libraries))
    hidden_members = Document.objects.filter(tracker_item__isnull=False).exclude(kb__in=libraries)
    inside = (Q(document__isnull=True) | Q(document__kb__in=libraries) if joined else
              Q(document_id__isnull=True) | Q(document_id__in=Document.objects.filter(kb__in=libraries).values("pk")))
    return rows.filter(inside).exclude(item_id__in=hidden_members.values("tracker_item_id"))


def visible_uploads(visible_docs):
    return Q(item__isnull=False) & _visible_members(visible_docs, "item_id")


def visible_items(visible_docs):
    return visible_uploads(visible_docs) | Q(item_id__in=project_items(visible_docs))


def selected_ids(post):
    ids = json.loads(post.get("row_ids", ""))
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 500 or
            any(type(pk) is not int or not 0 < pk < 2**63 for pk in ids) or len(set(ids)) != len(ids)):
        raise ValueError
    return ids


@transaction.atomic
def queue_retries(tracker, scoped_rows, ids):
    """Validate the entire selection under the same lock as individual retries."""
    from . import archive_tracker

    if not tracker.enabled:
        raise ValueError("请先启用追踪表。")
    rows = scoped_rows.filter(pk__in=ids, source_row__isnull=True, feed__isnull=True,
                              status__in=("done", "failed", "proposed"))
    selection = list(rows.select_for_update().values_list("document_id", "item_id", "item__project_id"))
    if len(selection) != len(ids):
        raise ValueError("请先确认记录存在、材料均已入库且记录未在抽取中。")
    projects = {project for _, _, project in selection if project}
    if projects:
        if len(projects) != len(ids):
            raise ValueError("请选择同一追踪表中的项目记录。")
        archive_tracker.sync(tracker.kb, projects, retry=True)
        return []
    groups = {item for _, item, _ in selection if item}
    sources = {doc for doc, item, _ in selection if not item}
    members = Document.objects.filter(tracker_item_id__in=groups).order_by("pk")
    first = {}
    for item_id, doc_id, status in members.values_list("tracker_item_id", "pk", "status"):
        if status != Document.Status.COMPLETED:
            raise ValueError("请先确认记录存在、材料均已入库且记录未在抽取中。")
        first.setdefault(item_id, doc_id)
    if (len(first) != len(groups) or Document.objects.filter(
            pk__in=sources, status=Document.Status.COMPLETED).count() != len(sources)):
        raise ValueError("请先确认记录存在、材料均已入库且记录未在抽取中。")
    if sources and not any(not f.get("spreadsheet") for f in tracker.fields) and Document.objects.filter(
            pk__in=sources, split_pdf_reports=False).exists():
        raise ValueError("请先配置抽取字段。")
    if rows.update(status=TrackerRow.Status.PENDING, error="", updated_at=timezone.now()) != len(ids):
        raise ValueError("记录状态已变化，请刷新后重试。")
    return list(sources.union(first.values()))


def library_items(kb, visible_docs):
    return TrackerItem.objects.filter(tracker__kb=kb).filter(_visible_members(visible_docs, "pk"))


def supports_item_uploads(kb, *, has_feeds=None):
    return (kb.category == "manual" and not kb.table_query
            and not (kb.feeds.exists() if has_feeds is None else has_feeds))


def accepts_items(kb, tracker, *, has_feeds=None):
    return bool(tracker and tracker.enabled and supports_item_uploads(kb, has_feeds=has_feeds))


def appendable_documents(kb, docs, user):
    """Whole records only. Never attach files to one spreadsheet row or a staged replacement."""
    from .access import managed_q
    from .models import SharePointFile
    from .spreadsheet_rows import row_documents_q

    active = (docs.filter(managed_q(user, "kb__"), kb__feed_record__isnull=True)
              .exclude(kb__slug__startswith="syncitem-")
              .exclude(status__in=[Document.Status.DISABLED, Document.Status.SUPERSEDED]))
    groups = library_items(kb, active)
    standalone = Q(tracker_item__isnull=True, split_pdf_reports=False) & ~row_documents_q()
    conflicting = TrackerRow.objects.filter(document_id=OuterRef("pk")).exclude(
        tracker__kb=kb, source_row__isnull=True, feed__isnull=True, report_number=0, item__isnull=True)
    replacements = SharePointFile.objects.filter(pending_id=OuterRef("pk"), current__isnull=False)
    return active.filter(
        Q(tracker_item__in=groups) | (standalone & ~Exists(conflicting) & ~Exists(replacements))
    )


def appendable_rows(tracker, docs, user):
    targets = appendable_documents(tracker.kb, docs, user)
    return tracker.rows.filter(Q(document__in=targets, document__tracker_item__isnull=True) |
                               Q(item_id__in=targets.values("tracker_item_id")),
                               source_row__isnull=True, feed__isnull=True, report_number=0)


def _item_for_upload(kb, tracker, user, title, target_id, target_doc):
    if target_id is None and target_doc is None:
        item = TrackerItem.objects.create(tracker=tracker, name=title)
        TrackerRow.objects.create(tracker=tracker, item=item)
        return item
    from .views import _scope_docs
    scope = _scope_docs(kb, user)
    if target_doc is not None:
        # A single document may predate extraction or have no fields configured.
        # Only create its record on explicit upload, under the same tracker lock as ingestion.
        doc = (appendable_documents(kb, scope, user).select_for_update(of=("self",))
               .only("tracker_item_id", "original_name").filter(pk=target_doc).first())
        if not doc:
            raise ValueError("找不到可以补充材料的记录。")
        identity = {"item_id": doc.tracker_item_id} if doc.tracker_item_id else {"document": doc}
        row, _ = TrackerRow.objects.select_for_update().get_or_create(
            tracker=tracker, source_row=None, report_number=0, feed=None, **identity)
    else:
        row = appendable_rows(tracker, scope, user).select_for_update(of=("self",)).filter(pk=target_id).first()
        if not row:
            raise ValueError("找不到可以补充材料的记录。")
    if row.item_id:
        item = row.item
    else:
        # Replacing the document identity also invalidates an in-flight single-file
        # extraction. Its final write is conditional on the old identity and claim.
        item = TrackerItem.objects.create(tracker=tracker, name=row.record_name[:200])
        if not Document.objects.filter(pk=row.document_id, tracker_item__isnull=True).update(tracker_item=item):
            raise ValueError("找不到可以补充材料的记录。")
        from .models import DocumentPlacement
        # Keep the location when a standalone upload or synced file becomes a group.
        DocumentPlacement.objects.filter(
            Q(document_id=row.document_id) | Q(sync_file__current_id=row.document_id)
        ).update(document=None, sync_file=None, item=item)
        row.item, row.document = item, None
    # Persist the user's request across indexing, restarts and retries. Ordinary
    # re-extraction of this same record must still go through change review.
    row.append_requested_at = timezone.now()
    row.status, row.proposed_values, row.proposed_sources, row.error = TrackerRow.Status.PENDING, {}, {}, ""
    row.save(update_fields=["item", "document", "append_requested_at", "status",
                            "proposed_values", "proposed_sources", "error", "updated_at"])
    return item


def upload_target(kb, user, post):
    """Apply the same record and permission checks to direct and staged requests."""
    mode = post.get("record_mode", "individual")
    if mode not in ("individual", "group", "append"):
        raise ValueError("请选择登记方式。")
    if mode == "append":
        from .access import can_manage_kb
        if not can_manage_kb(user, kb):
            raise ValueError("只有知识库管理员可以修改已有记录。")
    title = post.get("item_name", "").strip()
    if mode == "group" and not 1 <= len(title) <= 200:
        raise ValueError("请输入记录名称，最多 200 个字符。")
    target_id = target_doc = None
    if mode == "append":
        row_id, doc_id = post.get("target_row"), post.get("target_document")
        if bool(row_id) == bool(doc_id):
            raise ValueError("找不到可以补充材料的记录。")
        if doc_id:
            try:
                target_doc = uuid.UUID(doc_id)
            except ValueError:
                raise ValueError("找不到可以补充材料的记录。") from None
        elif row_id.isascii() and row_id.isdecimal() and len(row_id) <= 19 and 0 < int(row_id) < 2**63:
            target_id = int(row_id)
        else:
            raise ValueError("找不到可以补充材料的记录。")
    token = post.get("tracker_upload_key")
    try:
        key = uuid.uuid4() if not token and mode == "individual" else uuid.UUID(token or "")
    except ValueError:
        raise ValueError("上传标识无效，请刷新后重试。") from None
    if not supports_item_uploads(kb):
        raise TrackerUnavailable("只有手动上传的文档库支持将文件合为一条记录。")
    if target_doc is None and not KbTracker.objects.filter(kb=kb, enabled=True).exists():
        raise TrackerUnavailable("请先启用文档追踪表。")
    return mode, title, target_id, target_doc, key


def existing_upload(kb, user, key, target_id, target_doc):
    previous = Document.objects.select_related("tracker_item__tracker").filter(tracker_upload_key=key).first()
    if previous is None:
        return None
    item = previous.tracker_item
    if (previous.uploaded_by_id != user.pk or not item or item.tracker.kb_id != kb.pk
            or (target_id is not None and not item.tracker.rows.filter(pk=target_id, item=item).exists())
            or (target_doc is not None and not item.documents.filter(pk=target_doc).exists())):
        raise ValueError("上传标识已使用，请重新选择文件。")
    return item.pk


def upload(kb, user, files, post, page_embed):
    from .views import _create_manual_document
    from .pipeline import process_document_async
    from .tracker_archives import expanded_uploads, is_zip
    mode, title, target_id, target_doc, key = upload_target(kb, user, post)
    created, ids = [], []
    with expanded_uploads(files) as batches:
        from .spreadsheet_rows import checked_mode
        choices = json.loads(post['spreadsheet_modes']) if 'spreadsheet_modes' in post else [''] * len(files)
        if not isinstance(choices, list) or len(choices) != len(files):
            raise ValueError('请选择有效的表格入库方式。')
        sheet_modes = {id(member): checked_mode(choice) for choice, batch in zip(choices, batches) for member in batch}
        if mode == "individual":
            groups = [(Path(f.name).stem[:200] if is_zip(f) else f.name[:200], batch,
                       _upload_identity(key, post, f, i))
                      for i, (f, batch) in enumerate(zip(files, batches))]
        else:
            groups = [(title, [f for batch in batches for f in batch], key)]
        try:
            with transaction.atomic():
                if target_doc is not None:
                    # The document list also supports grouping without turning on AI extraction.
                    tracker, _ = KbTracker.objects.select_for_update().get_or_create(kb=kb, defaults={"enabled": False})
                else:
                    tracker = KbTracker.objects.select_for_update().filter(kb=kb, enabled=True).first()
                if tracker is None or not supports_item_uploads(kb):
                    raise TrackerUnavailable("此知识库当前无法登记文档记录。")
                from .document_folders import upload_folder
                from .models import DocumentPlacement
                folder = upload_folder(kb, post.get("document_folder")) if mode != "append" else None
                for name, members, group_key in groups:
                    previous = existing_upload(kb, user, group_key, target_id, target_doc)
                    if previous:
                        ids.append(previous)
                        continue
                    item = _item_for_upload(kb, tracker, user, name, target_id, target_doc)
                    if folder:
                        DocumentPlacement.objects.create(folder=folder, item=item)
                    ids.append(item.pk)
                    for i, file in enumerate(members):
                        doc = _create_manual_document(kb, file, user, page_embed=page_embed,
                                                      spreadsheet_mode=sheet_modes[id(file)])
                        created.append(doc)
                        Document.objects.filter(pk=doc.pk).update(tracker_item=item, tracker_upload_key=group_key if i == 0 else None)
        except Exception:
            for doc in created:
                doc.file.storage.delete(doc.file.name)
            raise
    if created:
        transaction.on_commit(lambda: process_document_async(created[0].pk))
    return ids


def _upload_identity(batch, post, file, index):
    # One POST per file makes index alone ambiguous. Include the original relative
    # path and bytes so older clients reusing a batch UUID cannot lose a package.
    digest = hashlib.sha256()
    try:
        for chunk in file.chunks():
            digest.update(chunk)
    finally:
        if not file.closed:
            file.seek(0)
    identity = [index, post.get("document_folder"), post.get("relative_path"), file.name, digest.hexdigest()]
    return uuid.uuid5(batch, json.dumps(identity, ensure_ascii=False))


def source_removed(sender, instance, **kwargs):
    if not instance.tracker_item_id:
        return
    item_id = instance.tracker_item_id
    members = Document.objects.filter(tracker_item_id=item_id)
    remaining = members.order_by("created_at").values_list("pk", flat=True).first()
    if not remaining:
        TrackerItem.objects.filter(pk=item_id).delete()
        return
    row = TrackerRow.objects.filter(item_id=item_id)
    with transaction.atomic():
        current = row.select_for_update().first()
        if not current:
            return
        manual = {key: current.values[key] for key, ref in current.field_sources.items()
                  if ref is None and key in current.values}
        changed = row.update(status=TrackerRow.Status.PENDING, values=manual, field_sources=dict.fromkeys(manual),
                             proposed_values={}, proposed_sources={}, error="", updated_at=timezone.now())
    if changed:
        failed = members.filter(status=Document.Status.FAILED).only("tracker_item_id", "original_name").first()
        if failed:
            source_failed(failed)
        else:
            from .tracker import run_extraction_async
            transaction.on_commit(lambda: run_extraction_async(remaining))


def source_failed(doc):
    if doc.tracker_item_id:
        TrackerRow.objects.filter(item_id=doc.tracker_item_id).update(
            status=TrackerRow.Status.FAILED, proposed_values={}, proposed_sources={}, updated_at=timezone.now(),
            error=("材料处理失败，请重试原文件：" + doc.original_name)[:300])


def resume_ready_items(*, enqueue=None):
    """Recover a pending extraction if the process stopped after indexing the last source."""
    from .tracker import run_extraction_async
    members = Document.objects.filter(tracker_item_id=OuterRef("item_id"))
    rows = TrackerRow.objects.filter(status=TrackerRow.Status.PENDING, item__isnull=False, tracker__enabled=True)
    ready = (rows.filter(~Exists(members.exclude(status=Document.Status.COMPLETED)))
             .annotate(source=Subquery(members.order_by("pk").values("pk")[:1]))
             .exclude(source__isnull=True).order_by().values_list("source", flat=True))
    schedule = enqueue or run_extraction_async
    for source in ready:
        schedule(source)


def group_text(item):
    """Legacy flat text projection. Record extraction sends each attachment with its title."""
    from collections import defaultdict
    from django.db.models import Value
    from django.db.models.functions import Length, StrIndex, Substr
    from .tracker import _MAX_CONTENT_CHARS, _OMISSION, _excerpt_lengths, _md_head_tail

    # SQLite length/substr stop at U+0000. Keep the legacy Python slicing for those texts only.
    measured = item.documents.order_by("created_at", "pk").annotate(
        size=Length("md_content"), nul=StrIndex("md_content", Value("\x00")))
    metadata = list(measured.values_list("pk", "original_name", "size", "nul"))
    unusual = dict(item.documents.filter(pk__in=[pk for pk, _, _, nul in metadata if nul])
                   .values_list("pk", "md_content"))
    docs = [(pk, name, len(unusual[pk]) if nul else size) for pk, name, size, nul in metadata]
    excerpts = {}
    headers = [f"\n【来源 {i}：{name}】\n" for i, (_, name, _) in enumerate(docs, 1)]
    remaining = _MAX_CONTENT_CHARS - sum(map(len, headers))
    by_limits = defaultdict(list)
    for pos, (pk, _, size) in enumerate(sorted(docs, key=lambda d: d[2])):
        share = remaining // (len(docs) - pos)
        if share < 32:
            raise ValueError("材料数量超过单次抽取容量，请拆分记录。")
        limits = _excerpt_lengths(share - 24) if size > share else None
        if pk in unusual:
            excerpts[pk] = _md_head_tail(unusual[pk], sum(limits)) if limits else unusual[pk]
        else:
            by_limits[limits].append(pk)
        remaining -= sum(limits) + len(_OMISSION) if limits else size

    for limits, ids in by_limits.items():
        rows = item.documents.filter(pk__in=ids).order_by()
        if limits:
            head, tail = limits
            for pk, start, end in rows.values_list("pk", Substr("md_content", 1, head),
                                                   Substr("md_content", Value(-tail))):
                excerpts[pk] = start + _OMISSION + end
        else:
            excerpts.update(rows.values_list("pk", "md_content"))
    return "".join(header + excerpts[pk] for header, (pk, _, _) in zip(headers, docs))
