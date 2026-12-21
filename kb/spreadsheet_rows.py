"""Explicit table-query libraries: preserve worksheet rows without model calls."""
from __future__ import annotations

import csv
import html
import io
import json
import math
import zipfile
from datetime import date, datetime, time
from pathlib import Path

from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from .spreadsheet_documents import MAX_COLUMNS, MAX_EXPANDED_BYTES, MAX_FILE_BYTES, MAX_ROWS

SPREADSHEET_TYPES = frozenset({'csv', 'tsv', 'xlsx', 'xlsm'})


def is_table_query_kb(kb):
    return bool(kb.table_query or (kb.parent_id and kb.parent.table_query))


def default_mode(kb):
    root = kb.parent if kb.parent_id else kb
    return root.spreadsheet_default or ('rows' if is_table_query_kb(kb) else 'vector')


def checked_mode(value, *, inherit=True):
    if value not in (('', 'vector', 'rows') if inherit else ('vector', 'rows')):
        raise ValueError('请选择有效的表格入库方式。')
    return value


def uses_rows(doc):
    return doc.file_type in SPREADSHEET_TYPES and (doc.spreadsheet_mode or default_mode(doc.kb)) == 'rows'


def row_documents_q():
    """Document queryset counterpart of uses_rows, including pre-override libraries."""
    global_rows = Q(kb__parent__spreadsheet_default='rows') | Q(kb__parent=None, kb__spreadsheet_default='rows')
    legacy = Q(kb__parent__spreadsheet_default='') | Q(kb__parent=None, kb__spreadsheet_default='')
    global_rows |= legacy & (Q(kb__table_query=True) | Q(kb__parent__table_query=True))
    return Q(file_type__in=SPREADSHEET_TYPES) & (Q(spreadsheet_mode='rows') | Q(spreadsheet_mode='') & global_rows)


SUSPENDED_MODE_CHANGE = "spreadsheet_rebuild"


def _requeue(ids):
    from .models import Document, TrackerRow
    from .pipeline import process_document_async
    if not ids:
        return 0
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        # A changed default also applies when a suspended spreadsheet is resumed.
        Document.objects.filter(pk__in=batch, status=Document.Status.DISABLED).update(
            spreadsheet_revision=F('spreadsheet_revision') + 1, resume_status=SUSPENDED_MODE_CHANGE, updated_at=timezone.now())
        Document.objects.filter(pk__in=batch).exclude(status=Document.Status.DISABLED).update(
            spreadsheet_revision=F('spreadsheet_revision') + 1, status=Document.Status.PENDING,
            md_content='', html_content='', html_built_at=None, chunk_count=0, error_msg='',
            stage_detail='等待按新的表格入库方式处理', updated_at=timezone.now())
        TrackerRow.objects.filter(document_id__in=batch, source_row__isnull=False).exclude(document__status=Document.Status.DISABLED).delete()
    transaction.on_commit(lambda: process_document_async(ids[0]), robust=True)
    return len(ids)


@transaction.atomic
def change_default(kb, mode):
    from .models import Document, KnowledgeBase
    mode = checked_mode(mode, inherit=False)
    root = KnowledgeBase.objects.select_for_update().get(pk=kb.pk)
    if root.parent_id or root.purpose in (KnowledgeBase.Purpose.GALLERY, KnowledgeBase.Purpose.DRAWINGS):
        raise ValueError('请在所属知识库设置表格默认入库方式。')
    docs = Document.objects.filter(Q(kb=root) | Q(kb__parent=root), file_type__in=SPREADSHEET_TYPES,
                                    spreadsheet_mode='').exclude(status=Document.Status.SUPERSEDED)
    # Resolve the previous effective value before writing the new default.
    changed = list((docs.exclude(row_documents_q()) if mode == 'rows' else docs.filter(row_documents_q()))
                   .values_list('pk', flat=True))
    root.spreadsheet_default = mode
    root.save(update_fields=['spreadsheet_default', 'updated_at'])
    return _requeue(changed)


@transaction.atomic
def change_document(doc, mode):
    from .models import Document, SharePointFile
    mode = checked_mode(mode)
    current = Document.objects.select_for_update().select_related('kb__parent').get(pk=doc.pk)
    if not current.is_spreadsheet or current.status in (Document.Status.DISABLED, Document.Status.SUPERSEDED):
        raise ValueError('请选择可编辑的 Excel、CSV 或 TSV 文件。')
    # A synced replacement may already be staged. Keep both revisions on the same preference.
    pair = SharePointFile.objects.filter(Q(current=current) | Q(pending=current)).values_list('current_id', 'pending_id').first()
    docs = Document.objects.filter(pk__in=pair or [current.pk], file_type__in=SPREADSHEET_TYPES)
    changes = [d.pk for d in docs.select_related('kb__parent') if (d.spreadsheet_mode or default_mode(d.kb))
               != (mode or default_mode(d.kb))]
    docs.update(spreadsheet_mode=mode, updated_at=timezone.now())
    return _requeue(changes)


def _value(value):
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('表格包含无法保存的非有限数值，请修正后重试。')
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)


def drop_vector_index(doc):
    from chromadb.errors import NotFoundError
    from . import folder_vectors, keyword_index
    from .index_batches import text_chunk_ids
    from .pipeline import (
        _chroma_collection_name, _kb_persist_dir, _md_for_embedding, _section_aware_chunk,
        chroma_client, closing_chroma,
    )
    from .spreadsheet_documents import spreadsheet_to_markdown
    from .models import ChunkProvenance
    slug, name = doc.kb.slug, doc.original_name
    shared = doc.kb.documents.filter(original_name=name).exclude(pk=doc.pk).exists()
    if (_kb_persist_dir(slug) / 'chroma.sqlite3').is_file():
        with folder_vectors.source_write(slug), closing_chroma(chroma_client(slug)) as client:
            try:
                col = client.get_collection(_chroma_collection_name(slug), embedding_function=None)
            except NotFoundError:
                col = None
            if col is not None:
                if shared:
                    # Old multi-document collections may have identical filenames.
                    # Their deterministic text IDs include the document UUID.
                    md = spreadsheet_to_markdown(doc.file.path, doc.file_type)
                    chunks = _section_aware_chunk(_md_for_embedding(md), name)
                    ids = text_chunk_ids(chunks, doc.pk, (col.metadata or {}).get('embedding_fingerprint'))
                    for start in range(0, len(ids), 256):
                        col.delete(ids=ids[start:start + 256])
                    keyword_index.delete_ids(slug, ids)
                else:
                    col.delete(where={'source': name})
    if not shared and not keyword_index.delete_doc(slug, name):
        raise ValueError('旧关键词索引未清理，可重试此文件。')
    ChunkProvenance.objects.filter(document=doc).delete()


def _label(value):
    return '' if value is None else str(value)


def _parse_sheet(title, matrix):
    from openpyxl.utils import get_column_letter

    populated = []
    width = 0
    for number, source in enumerate(matrix, 1):
        if number > MAX_ROWS:
            raise ValueError(f'表格超过 {MAX_ROWS} 行，请拆分后上传；未保存部分数据。')
        values = list(source)
        while values and values[-1] is None:
            values.pop()
        if len(values) > MAX_COLUMNS:
            raise ValueError('表格超过 1000 列，请拆分后上传；未保存部分数据。')
        if not any(value is not None and value != '' for value in values):
            continue
        width = max(width, len(values))
        populated.append((number, [_value(value) for value in values]))
    if not populated:
        return {'sheet': title, 'header_row': None, 'columns': [], 'rows': []}

    header_number, header = populated[0]
    columns = []
    labels = []
    used = set()
    # Include cells beyond the header's width instead of dropping their values.
    for index in range(width):
        original = _label(header[index]) if index < len(header) else ''
        base = original if original.strip() else 'Column ' + get_column_letter(index + 1)
        label = base
        suffix = 2
        while label in used:
            label = f'{base} ({suffix})'
            suffix += 1
        used.add(label)
        labels.append(label)
        columns.append({'column': get_column_letter(index + 1),
                        'original_header': original, 'field': label})
    rows = [(number, {label: values[index] if index < len(values) else None
                      for index, label in enumerate(labels)})
            for number, values in populated[1:]]
    return {'sheet': title, 'header_row': header_number, 'columns': columns, 'rows': rows}


def read_spreadsheet_rows(path, file_type):
    """First nonempty row is the header; data rows retain original source positions."""
    if file_type not in SPREADSHEET_TYPES:
        raise ValueError('表格查询库仅支持 XLSX、XLSM、CSV 和 TSV 文件。')
    with Path(path).open('rb') as source:
        payload = source.read(MAX_FILE_BYTES + 1)
    if not payload:
        raise ValueError('上传的表格文件为空。')
    if len(payload) > MAX_FILE_BYTES:
        raise ValueError('表格文件超过 25 MB，请拆分后上传。')
    if file_type in {'csv', 'tsv'}:
        encodings = (['utf-16'] if payload.startswith((b'\xff\xfe', b'\xfe\xff'))
                     else ['utf-8-sig', 'gb18030', 'latin-1'])
        for encoding in encodings:
            try:
                text = payload.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=',;\t|')
        except csv.Error:
            dialect = csv.excel_tab if file_type == 'tsv' else csv.excel
        # The file-size bound already limits memory. Python's smaller process
        # default otherwise rejects an intact long text cell at 131072 chars.
        csv.field_size_limit(max(csv.field_size_limit(), MAX_FILE_BYTES))
        try:
            return [_parse_sheet('CSV' if file_type == 'csv' else 'TSV',
                                 csv.reader(io.StringIO(text), dialect))]
        except csv.Error as exc:
            raise ValueError(f'无法读取 CSV/TSV 表格：{exc}') from exc
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            entries = archive.infolist()
            if len(entries) > 5000 or sum(entry.file_size for entry in entries) > MAX_EXPANDED_BYTES:
                raise ValueError('Excel 解压内容过大，请拆分后上传。')
        from openpyxl import load_workbook
        # Preserve formula source; do not execute formulas, macros or links.
        book = load_workbook(io.BytesIO(payload), read_only=True, data_only=False, keep_links=False)
        try:
            result = []
            for sheet in book.worksheets:
                sheet.reset_dimensions()
                result.append(_parse_sheet(sheet.title, sheet.iter_rows(values_only=True)))
            return result
        finally:
            book.close()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('无法读取 Excel 文件，请确认文件未损坏或加密。') from exc


def import_spreadsheet_document(document):
    """Replace one source's rows and publish its terminal state atomically."""
    from .models import Document, KbTracker, KnowledgeBase, TrackerRow

    sheets = read_spreadsheet_rows(document.file.path, document.file_type)
    total = sum(len(sheet['rows']) for sheet in sheets)
    if not total:
        raise ValueError('表格中没有可查询的数据行；首个非空行应为表头，后续行为数据。')
    root_id = document.kb.parent_id or document.kb_id
    manifest = {'kind': 'spreadsheet_rows', 'source': document.original_name,
                'row_count': total,
                'sheets': [{key: value for key, value in sheet.items() if key != 'rows'}
                           | {'row_count': len(sheet['rows'])} for sheet in sheets]}
    metadata = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False)
    with transaction.atomic():
        from .document_controls import lock_publication
        lock_publication(document)
        root = KnowledgeBase.objects.select_for_update().get(pk=root_id)
        current = Document.objects.select_for_update().select_related('kb__parent').get(pk=document.pk)
        if current.status == Document.Status.DISABLED:
            return
        if not uses_rows(current):
            raise ValueError('该文件未启用按行追踪。')
        if current.spreadsheet_revision != document.spreadsheet_revision:
            raise ValueError('该文件的入库方式已更改。')
        tracker, _ = KbTracker.objects.get_or_create(kb=root, defaults={'enabled': True})
        tracker = KbTracker.objects.select_for_update().get(pk=tracker.pk)
        fields = list(tracker.fields)
        labels = {field['label'] for field in fields}
        for sheet in sheets:
            for column in sheet['columns']:
                if column['field'] not in labels:
                    fields.append({'label': column['field'], 'spreadsheet': True})
                    labels.add(column['field'])
        if tracker.fields != fields:
            tracker.fields = fields
            tracker.schema_version += 1
        tracker.enabled = True
        tracker.save(update_fields=['fields', 'enabled', 'schema_version', 'updated_at'])
        TrackerRow.objects.filter(document=current, source_row__isnull=False).delete()
        pending = []
        for sheet_index, sheet in enumerate(sheets, 1):
            for number, values in sheet['rows']:
                pending.append(TrackerRow(
                    tracker=tracker, document=current, source_sheet=sheet['sheet'],
                    source_row=number, external_id=f'sheet-{sheet_index}:row-{number}',
                    values=values, schema_version=tracker.schema_version,
                    status=TrackerRow.Status.DONE,
                ))
                if len(pending) >= 500:
                    TrackerRow.objects.bulk_create(pending, batch_size=500)
                    pending = []
        if pending:
            TrackerRow.objects.bulk_create(pending, batch_size=500)
        current.md_content = metadata
        current.html_content = ('<p>已按原始行列保存，可进行表格查询、筛选和统计。</p><pre>'
                                + html.escape(metadata) + '</pre>')
        current.html_built_at = timezone.now()
        current.chunk_count = 0
        current.status = Document.Status.COMPLETED
        current.stage_detail = f'已导入 {total} 行表格数据'
        current.error_msg = ''
        current.save(update_fields=['md_content', 'html_content', 'html_built_at', 'chunk_count',
                                    'status', 'stage_detail', 'error_msg', 'updated_at'])
        kb = current.kb
        complete = kb.documents.filter(status=Document.Status.COMPLETED)
        kb.doc_count = complete.count()
        kb.chunk_count = complete.aggregate(total=Sum('chunk_count'))['total'] or 0
        kb.save(update_fields=['doc_count', 'chunk_count', 'updated_at'])
        from .descriptions import enqueue_import
        from .sharepoint_sync import publish
        publish(current)
        from .tracker_sheet_ingestion import document_ready
        document_ready(current)
        from .archive import document_ready as archive_document_ready
        archive_document_ready(current)
        enqueue_import(current)
        if current.tracker_item_id:
            from .tracker import run_extraction_async
            transaction.on_commit(lambda: run_extraction_async(current.pk), robust=True)
    return total
