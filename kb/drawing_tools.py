"""Exact drawing and BOM reads from authorized, completed sheets and their indexed evidence."""
import json
import re

from django.urls import reverse

from .drawing_catalog import _ids, available, drawing_ids, indexed_parts, title_ids
from .drawing_reader import COLUMNS, identifier

SHEET_LIMIT = 4
ROW_LIMIT = 30


def _fields(group, values):
    return {k: values[k] for k in COLUMNS[group] if values.get(k)}


def _bom_rows(sheet, item, part_no):
    for row in sheet.data['bom']:
        if item and row.get('item', '').strip().upper() != item.upper():
            continue
        if part_no and identifier(part_no) not in _ids(row, ('part_no', 'drawing', 'vendor_no', 'wdc')):
            continue
        yield _fields('bom', row)


def _sheet_info(sheet):
    doc = sheet.document
    lib = doc.kb.parent if doc.kb.parent_id else doc.kb
    return {
        'sheet_id': sheet.pk, 'source': doc.original_name, 'page': sheet.page,
        'source_url': reverse('kb:drawing_detail', args=[lib.slug, sheet.pk]),
        'kb_slug': lib.slug, 'kind': sheet.data['kind'],
        'reviewed': bool(sheet.reviewed_at), 'title': _fields('title', sheet.data['title']),
        'assembly_status': sheet.data.get('assembly_status', {}),
        'bom_rows_on_sheet': len(sheet.data['bom']),
    }


def _evidence(selection, chunks, query):
    """Bind results to current indexed chunks in the same call, preserving earlier selections."""
    if not chunks or len(chunks) > 16:
        return {'error': '请按 sheet_id、明细项号或零件号缩小范围，或用 drawing_lookup 分段查询。'}
    with selection.lock:
        pending = selection.pending
        previous = selection.state.get('selected_ids', [])
        scope = list({row['kb_slug'] for row in chunks})
        directory = json.loads(selection.discover(chunks, scope, query=query, limit=len(chunks)))
        ids = [row['candidate_id'] for row in directory.get('candidates', [])]
        if len(ids) != len(chunks):
            return {'error': directory.get('error') or '未能核对所有图纸来源，请缩小查询范围。'}
        read = json.loads(selection.read(ids, include_images=False))
        if read.get('error') or read.get('not_loaded'):
            return {'error': read.get('error') or '图纸来源未完整载入，请缩小查询范围。'}
        combined = list(dict.fromkeys([*previous, *ids]))
        if pending or len(combined) > 16:
            return {'candidate_ids': ids, 'needs_selection': True}
        chosen = json.loads(selection.select(combined))
        if chosen.get('error'):
            return chosen
        return {'selected_candidate_ids': ids, 'needs_selection': False,
                'evidence_status': '原文已读取且引用已选定。可直接回答，无需重复调用 kb_select_evidence。'}


def direct_tools(libraries, children, allowed, selection, default_slug=''):
    def fetch(number, slug, revision, sheet_id, sheet_offset, *, bom=False, item='', part_no='',
              offset=0, limit=ROW_LIMIT):
        number, slug, revision = number.strip(), slug.strip() or default_slug, revision.strip()
        key = identifier(number)
        if (not key or len(number) > 160 or len(revision) > 80 or len(item) > 80 or len(part_no) > 160
                or min(sheet_offset, sheet_id, offset) < 0 or not 1 <= limit <= ROW_LIMIT):
            return {'error': '请提供完整图号或编号，使用非负偏移量，明细数量为 1–30。'}
        scope = libraries.filter(purpose='drawings')
        if slug:
            lib = scope.filter(slug=slug).first()
            if not lib or not allowed(lib):
                return {'error': '请选择可读的工程图纸库。'}
            scope = scope.filter(slug__in=children(lib) if lib.is_folder else [lib.slug])
        sheets = available(scope.filter(is_folder=False))
        if sheet_id:
            sheets = sheets.filter(pk=sheet_id)
        # Read only title blocks for the identifier pass. Avoid loading BOMs,
        # page annotations and document text for every other drawing.
        matches = [pk for pk, title in sheets.values_list('pk', 'data__title')
                   if key in title_ids(title) and
                   (not revision or title.get('revision', '').casefold() == revision.casefold())]
        ids = matches[sheet_offset:sheet_offset + SHEET_LIMIT]
        response = {'matching_sheets': len(matches), 'sheets': [],
                    'next_sheet_offset': sheet_offset + len(ids) if sheet_offset + len(ids) < len(matches) else None,
                    'notice': '按图页、版本分别返回。未复核的转录需核对原图。无明细只代表本页未提取到明细。'}
        if not ids:
            return response
        documents, chunks = {}, []
        for sheet in sheets.filter(pk__in=ids).select_related('document__kb__parent'):
            if not allowed(sheet.document.kb) or key not in drawing_ids(sheet):
                return {'error': '图纸权限或内容已变化，请重新查询。'}
            entry = _sheet_info(sheet)
            parts = indexed_parts(sheet, documents)
            if not parts:
                return {'error': '无法核对图纸的索引来源，请稍后重试。'}
            if bom:
                rows = list(_bom_rows(sheet, item.strip(), part_no.strip()))
                page = rows[offset:offset+limit]
                entry.update(bom=page, matching_rows=len(rows),
                             next_offset=offset+len(page) if offset+len(page) < len(rows) else None)
                wanted = {r.get('item') for r in page}
                evidence = [parts[0]]
                for chunk in parts:
                    text = chunk['text']
                    if chunk is parts[0] or 'BOM |' not in text:
                        continue
                    if None in wanted or wanted.intersection(re.findall(r'BOM \| item = ([^·\n]+?)(?= ·|\n|$)', text)):
                        evidence.append(chunk)
            else:
                entry['specs'] = _fields('specs', sheet.data['specs'])
                evidence = [c for c in parts if 'TITLE |' in c['text'] or 'SPECS |' in c['text']] or parts[:1]
            chunks.extend(evidence)
            response['sheets'].append(entry)
        if len(response['sheets']) != len(ids):
            return {'error': '图纸内容已变化，请重新查询。'}
        if len(json.dumps(response, ensure_ascii=False)) > 20000:
            return {'error': '结果过长，请指定 sheet_id 或缩小明细范围。'}
        sources = _evidence(selection, chunks, number)
        return sources if 'error' in sources else {**response, **sources}

    def drawing_info(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_id: int = 0,
                     sheet_offset: int = 0) -> str:
        """直接读取图号、供应商编号、WDC 或物料编号对应的图框、材料、表面处理、装配关系和复核状态。
        使用完整编号。多版多页分别返回，按 next_sheet_offset 翻页。可指定 revision 或 sheet_id。"""
        return json.dumps(fetch(drawing_no, kb_slug, revision, sheet_id, sheet_offset), ensure_ascii=False)

    def drawing_bom(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_id: int = 0,
                    item: str = '', part_no: str = '', offset: int = 0, limit: int = ROW_LIMIT,
                    sheet_offset: int = 0) -> str:
        """直接读取指定完整图号的物料清单 BOM。可按 item 项号、part_no 零件号或 WDC 精确筛选，保留前导零。
        按图页列出数量、描述、编号和已读取的规格。按 next_sheet_offset 翻图页，按 sheet_id 和 next_offset 翻明细。"""
        return json.dumps(fetch(drawing_no, kb_slug, revision, sheet_id, sheet_offset, bom=True,
                                item=item, part_no=part_no, offset=offset, limit=limit), ensure_ascii=False)

    return [drawing_info, drawing_bom]
