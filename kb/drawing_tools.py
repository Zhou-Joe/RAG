"""Exact drawing and BOM reads from authorized, completed sheets and their indexed evidence."""
import json
import re

from django.urls import reverse

from .drawing_catalog import _ids, assembly_refs, available, drawing_ids, drawing_libraries, indexed_parts
from .drawing_sets import Revision, canonical, compare_versions, register, related_ids
from .drawing_reader import COLUMNS, identifier

SHEET_LIMIT = 12
ROW_LIMIT = 30
VIEW_LIMIT = 8
VIEW_NAMES = (
    ('剖视图', '剖面图', 'SECTION'), ('详图', '局部放大图', 'DETAIL'),
    ('主视图', '正视图', 'FRONT', 'MAINVIEW'), ('俯视图', 'TOP', 'PLAN'),
    ('左视图', 'LEFT'), ('右视图', 'RIGHT'), ('等轴测图', '轴测图', 'ISOMETRIC'),
)


def _fields(group, values):
    return {k: values[k] for k in COLUMNS[group] if values.get(k)}


def _sheet_info(sheet):
    doc = sheet.document
    lib = doc.kb.parent if doc.kb.parent_id else doc.kb
    return {
        'sheet_id': sheet.pk, 'sheet_number': sheet.printed_number, 'source': doc.original_name, 'page': sheet.page,
        'source_url': reverse('kb:drawing_detail', args=[lib.slug, sheet.pk]),
        'kb_slug': lib.slug, 'kind': sheet.data['kind'],
        'reviewed': bool(sheet.reviewed_at), 'title': _fields('title', sheet.data['title']),
        'assembly_status': sheet.data.get('assembly_status', {}),
        'bom_rows_on_sheet': len(sheet.data['bom']),
    }


def _evidence(selection, chunks, query, *, view_files=None):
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
        for start in range(0, len(ids), 4):
            read = json.loads(selection.read(ids[start:start+4], include_images=False))
            if read.get('error') or read.get('not_loaded'):
                return {'error': read.get('error') or '图纸来源未完整载入，请缩小查询范围。'}
        if view_files:
            for cid in ids:
                row = selection.candidates[cid]['row']
                # Chat adds its deployment prefix to the canonical KB path.
                selection.view_images[cid] = [
                    f"/kb/doc/{row['doc_id']}/focus/?target={ref['id']}&v={ref['version']}&image={view_files[ref['id']]}"
                    for ref in row['source_regions'] if ref['id'] in view_files]
        combined = list(dict.fromkeys([*previous, *ids]))
        if pending or len(combined) > 16:
            return {'candidate_ids': ids, 'needs_selection': True}
        chosen = json.loads(selection.select(combined))
        if chosen.get('error'):
            return chosen
        return {'selected_candidate_ids': ids, 'needs_selection': False,
                'evidence_status': '原文已读取且引用已选定。可直接回答，无需重复调用 kb_select_evidence。'}


def _coverage(version):
    sheet = version.primary
    kb = sheet.document.kb
    return {'kb_slug': (kb.parent or kb).slug, 'drawing_no': sheet.data['title'].get('drawing', ''),
            'revision': version.revision, 'unidentified': version.unidentified, 'reviewed': version.reviewed,
            'sheet_count': version.count, 'expected_sheets': version.total, 'complete': version.complete,
            'missing_sheets': version.missing, 'inconsistent_totals': version.inconsistent,
            'variants': version.variants, 'conflicts': version.conflicts}


def _basic(version):
    """Only promote unambiguous common values. Keep assemblies multi-valued."""
    result = {'title': {}, 'specs': {}, 'conflicting_fields': [], 'next_assembly': [], 'final_assembly': []}
    for group in ('title', 'specs'):
        for row in version.groups[group]:
            key, value = next(iter(row['fields'].items()))
            if key in ('next_assembly', 'final_assembly'):
                if canonical(value):
                    result[key].append(value)
            elif row['conflict']:
                result['conflicting_fields'].append(row)
            else:
                result[group][key] = value
    for key in ('next_assembly', 'final_assembly'):
        result[key + '_ids'] = list(dict.fromkeys(ref for value in result[key] for ref in assembly_refs(value)))
    return result


def _batch_rows(version, group, selected_ids):
    # Assign repeated readings to their first source, even across a pagination boundary.
    for row in version.groups[group]:
        if row['sources'][0]['sheet_id'] in selected_ids:
            yield {**row, 'sources': [s for s in row['sources'] if s['sheet_id'] in selected_ids]}


def _bom(version, selected_ids, item, part_no, offset, limit):
    rows = []
    for row in _batch_rows(version, 'bom', selected_ids):
        fields = row['fields']
        if item and fields.get('item', '').strip().upper() != item.upper():
            continue
        if part_no and identifier(part_no) not in _ids(fields, ('part_no', 'drawing', 'vendor_no', 'wdc')):
            continue
        rows.append({**fields, 'conflict': row['conflict'], 'sources': row['sources']})
    return {'bom': rows[offset:offset+limit], 'matching_rows': len(rows), 'bom_items': version.bom_count,
            'next_offset': offset+limit if offset+limit < len(rows) else None}


def _parts(sheet, documents, mode, rows, changes):
    parts = indexed_parts(sheet, documents)
    groups = ['TITLE |']
    if mode == 'compare':
        groups.extend(change['group'].upper() + ' |' for change in changes
                      if 'group' in change and sheet.pk in (change.get('before_id'), change.get('after_id')))
    if mode == 'info':
        groups.append('SPECS |')
    if mode == 'revisions':
        groups.append('REVISIONS |')
    wanted = {r.get('item') for r in rows}
    evidence = []
    for chunk in parts:
        text = chunk['text']
        if chunk is parts[0] or any(label in text for label in groups):
            evidence.append(chunk)
        elif wanted and 'BOM |' in text:
            if None in wanted or wanted.intersection(re.findall(r'BOM \| item = ([^·\n]+?)(?= ·|\n|$)', text)):
                evidence.append(chunk)
    return evidence


def _matches_view(row, query):
    """Match a printed label first. Do not match a single letter inside words like DETAIL."""
    if not query:
        return True
    label = row.get('view', '')
    key = identifier(query)
    if key == identifier(label):
        return True
    if len(key) == 1:
        return bool(re.search(r'(?<![A-Z0-9])' + re.escape(key) + r'(?![A-Z0-9])', label.upper()))
    text = identifier(label or row.get('description', ''))
    terms = next((names for names in VIEW_NAMES if key in names), (key,))
    return any(term in text for term in terms)


def _views(sources, selection, number, query, view_number, offset):
    from .active_fields import shows_all_fields
    from .publication import digest
    from .source_focus import bind_drawing, view_digest, view_region
    query = query.strip()
    if view_number < 0 or len(query) > 100 or (query and not identifier(query)):
        return {'error': '请使用视图标签或图页中的视图序号。'}
    matches, available_views = [], []
    for sheet in sources:
        doc = sheet.document
        if not shows_all_fields(doc.kb) or doc.uses_spreadsheet_rows:
            continue
        if doc.kb.purpose != 'drawings' and doc.archive_record.source_digest != digest(doc.md_content):
            continue
        for i, row in enumerate(sheet.data['views']):
            if len(available_views) < 30:
                available_views.append({'sheet_id': sheet.pk, 'view_number': i+1, 'sheet': sheet.printed_number,
                                        'revision': sheet.data['title'].get('revision', '')[:48],
                                        'label': (row.get('view') or row.get('description', ''))[:100]})
            if (not view_number or i+1 == view_number) and _matches_view(row, query):
                matches.append((sheet, i))
    batch = matches[offset:offset+VIEW_LIMIT]
    if not batch:
        return {'views': [], 'matching_views': len(matches), 'available_views': available_views,
                'notice': '未展示图片。可按候选的 sheet_id 和 view_number 重新查询，找不到对应视图时不要猜测。'}
    parts, files, output, documents = [], {}, [], {}
    for sheet in dict.fromkeys(s for s, _ in batch):
        indices = [i for s, i in batch if s == sheet]
        rows = bind_drawing(sheet, indexed_parts(sheet, documents), 'views',
                            paths=[f'views.{i}' for i in indices])
        # Overlapping chunks can both contain the same view. Read it only once.
        bound = set()
        for part in rows:
            ids = {ref['id'] for ref in part['source_regions']}
            if ids - bound:
                parts.append(part)
                bound.update(ids)
        fingerprint = view_digest(sheet)
        for i in indices:
            ref = f'd.{sheet.pk}.views.{i}'
            if ref not in bound:
                return {'error': '视图与当前索引不一致，请核对原图。'}
            row = sheet.data['views'][i]
            if fingerprint and view_region(row):
                files[ref] = fingerprint
            title = sheet.data['title']
            output.append({'sheet_id': sheet.pk, 'page': sheet.page, 'view_number': i+1,
                           'drawing': title.get('drawing', ''), 'revision': title.get('revision', ''),
                           'sheet': title.get('sheet', ''), **_fields('views', row),
                           'image_available': ref in files})
    result = _evidence(selection, parts, number or query, view_files=files)
    if 'error' in result:
        return result
    end = offset+len(batch)
    return {**result, 'views': output, 'matching_views': len(matches),
            'next_offset': end if end < len(matches) else None,
            'notice': '选定来源后，image_available 为真时聊天自动展示原图裁片，否则只能查看图页。'
                      '工具返回的是识别文字，未向模型传送像素。'}


def direct_tools(libraries, children, allowed, selection, default_slug=''):
    from .source_focus import bind_drawing

    def fetch(mode, number, slug, revision='', sheet_id=0, sheet_offset=0, *, item='', part_no='',
              offset=0, limit=ROW_LIMIT, before='', after='', sheet_number=0, fields=None, view='', view_number=0):
        number, slug, revision = number.strip(), slug.strip() or default_slug, revision.strip()
        key = identifier(number)
        by_sheet = mode == 'views' and not number and sheet_id > 0
        if ((not key and not by_sheet) or len(number) > 160 or (revision and not canonical(revision))
                or len(revision) > 80 or len(item) > 80 or len(part_no) > 160
                or min(sheet_offset, sheet_id, sheet_number, offset) < 0 or not 1 <= limit <= ROW_LIMIT):
            return {'error': '请提供完整图号或编号，使用非负偏移量，明细数量为 1–30。'}
        scope = drawing_libraries(libraries)
        if slug:
            lib = scope.filter(slug=slug).first()
            if not lib or not allowed(lib):
                return {'error': '请选择可读的工程图纸库。'}
            scope = scope.filter(slug__in=children(lib) if lib.is_folder else [lib.slug])
        sheets = available(scope.filter(is_folder=False))
        ids = related_ids(sheets, number=number, revision=revision, sheet_id=sheet_id if by_sheet else 0)
        items = list(sheets.filter(pk__in=ids).select_related('document__kb__parent'))
        if len(items) != len(ids) or any(not allowed(s.document.kb) for s in items):
            return {'error': '图纸权限或内容已变化，请重新查询。'}
        drawings = register(items)
        versions = [v for d in drawings.values() for v in d.versions]
        if not by_sheet and any(not any(key in drawing_ids(s) for v in d.versions for s in v.sources) for d in drawings.values()):
            return {'error': '图纸内容已变化，请重新查询。'}
        response = {'versions': [], 'sheets': [],
                    'notice': '按 versions 分版汇总。识别结果直接可查，无需人工确认。缺页只表示当前可见范围未收录。冲突值分别列出来源。'
                              '同项号的重复行及冲突值均不得相加。收录顺序不代表放行顺序。'}
        if mode == 'compare':
            pair = (canonical(before), canonical(after))
            if not all(pair) or pair[0] == pair[1] or max(len(before), len(after)) > 80:
                return {'error': '请指定两个不同且明确的修订号。'}
            if len(drawings) != 1:
                return {'error': '请指定同一图纸库、同一图号及两个已收录版本。'}
            by_rev = {canonical(v.revision): v for v in versions if not v.unidentified}
            if not all(rev in by_rev for rev in pair):
                return {'error': '未找到同一图号的两个指定版本。'}
            versions = [by_rev[rev] for rev in pair]
            changes = [row for row in compare_versions(*versions) if not sheet_number or row['number'] == sheet_number]
            response.update(changes=changes[offset:offset+limit], matching_changes=len(changes),
                            next_offset=offset+limit if offset+limit < len(changes) else None,
                            comparison='仅对齐已收录的相同页次。缺页、页次不明和多个不同副本均不推断为设计变更。几何变化须核对原图。')
        sources = [s for v in versions for s in v.sources
                   if (not sheet_id or s.pk == sheet_id) and (not sheet_number or s.printed_number == sheet_number)]
        if mode == 'views':
            return _views(sources, selection, number, view, view_number, offset)
        if mode == 'compare' and (not sources or len(sources) > SHEET_LIMIT):
            return {'error': '请用 sheet_number 指定两版中至少一版已收录的图页。'}
        batch = sources[sheet_offset:sheet_offset+SHEET_LIMIT]
        documents = {}

        def collect(batch):
            end = sheet_offset + len(batch)
            response.update(matching_sheets=len(sources), sheets=[], versions=[],
                            next_sheet_offset=end if end < len(sources) else None)
            chunks = []
            for version in versions:
                selected = [s for s in version.sources if s in batch]
                if not selected and mode != 'compare':
                    continue
                partial = len(selected) != len(version.sources)
                summary = dict(_coverage(version), sheet_ids=[s.pk for s in selected], partial_read=partial)
                response['versions'].append(summary)
                if not selected:
                    continue
                selected_ids = set(summary['sheet_ids'])
                if partial and (sheet_id or mode == 'info'):
                    # An explicit source request includes its own repeated readings.
                    version = Revision(selected)
                if mode == 'info':
                    summary.update(_basic(version))
                elif mode == 'bom':
                    summary.update(_bom(version, selected_ids, item.strip(), part_no.strip(), offset, limit))
                elif mode == 'revisions':
                    summary['revision_history'] = list(_batch_rows(version, 'revisions', selected_ids))
                elif mode == 'sheets':
                    summary['pages'] = [dict(number=slot.number, sheet_ids=[s.pk for s in slot.sources if s in selected],
                                             variants=slot.variants) for slot in version.slots
                                        if any(s in selected for s in slot.sources)]
                for sheet in selected:
                    entry = _sheet_info(sheet)
                    rows = []
                    if mode == 'bom':
                        # Keep the legacy per-sheet view for direct single-sheet reads.
                        rows = [_fields('bom', row) for row in summary['bom']
                                if any(ref['sheet_id'] == sheet.pk for ref in row['sources'])]
                        # This batch has matches. Cite only their actual sheets,
                        # keeping the full set of headers for a no-match answer.
                        if summary['bom'] and not rows:
                            continue
                        if len(selected) == 1:
                            entry.update(bom=rows, matching_rows=summary['matching_rows'], next_offset=summary['next_offset'])
                    elif mode == 'info':
                        entry['specs'] = _fields('specs', sheet.data['specs'])
                    parts = _parts(sheet, documents, mode, rows, response.get('changes', []))
                    if not parts:
                        return None
                    paths = []
                    if mode == 'info' and fields:
                        paths = [f'{g}.{k}' for g in ('title', 'specs') for k in COLUMNS[g]
                                 if k in fields or f'{g}.{k}' in fields]
                    elif mode in ('bom', 'revisions'):
                        table = summary['bom' if mode == 'bom' else 'revision_history']
                        paths = [ref['path'] for row in table for ref in row['sources'] if ref['sheet_id'] == sheet.pk]
                    elif mode == 'sheets':
                        paths = ['title.sheet']
                    elif mode == 'compare':
                        from .drawing_catalog import _flatten
                        old = _flatten(sheet)
                        for change in response['changes']:
                            if change.get('after_id') == sheet.pk and change.get('path'):
                                paths.append(change['path'])
                            if change.get('before_id') == sheet.pk and change.get('before'):
                                paths.append(old[change['group'], change['label']][1])
                    chunks.extend(bind_drawing(sheet, parts, mode if mode == 'info' else '', paths=paths))
                    response['sheets'].append(entry)
            return chunks

        # Keep whole-source boundaries as we fit a batch to the citation and response limits.
        while True:
            chunks = collect(batch)
            if chunks is None:
                return {'error': '无法核对图纸的索引来源，请稍后重试。'}
            if not batch:
                return response
            if len(chunks) <= 16 and len(json.dumps(response, ensure_ascii=False)) <= 20000:
                break
            if mode == 'compare':
                return {'error': '请用 sheet_number 指定页次，或调小 limit 分批读取差异。'}
            if len(batch) == 1:
                return {'error': '单页结果过长，请缩小明细范围或用 drawing_lookup 分段查询。'}
            batch = batch[:len(batch)//2]
        evidence = _evidence(selection, chunks, number)
        return evidence if 'error' in evidence else {**response, **evidence}

    def drawing_info(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_id: int = 0,
                     sheet_offset: int = 0, fields: list[str] | None = None) -> str:
        """按完整图号、供应商编号、WDC 或物料编号分版汇总图框、材料、表面处理和装配关系。
        用 fields 指定需要原图定位的字段，如 ["material","finish","next_assembly","final_assembly"]。
        可指定 revision 或 sheet_id。partial_read 仅指本次选中图页，按 next_sheet_offset 翻页。"""
        return json.dumps(fetch('info', drawing_no, kb_slug, revision, sheet_id, sheet_offset, fields=fields), ensure_ascii=False)

    def drawing_bom(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_id: int = 0,
                    item: str = '', part_no: str = '', offset: int = 0, limit: int = ROW_LIMIT,
                    sheet_offset: int = 0) -> str:
        """按完整图号查跨页 BOM。使用 versions[].bom，可按 item 项号、part_no 零件号或 WDC 筛选，保留前导零。
        按每版 next_offset 翻明细，再按 next_sheet_offset 翻图页。partial_read 仅覆盖选中图页。"""
        return json.dumps(fetch('bom', drawing_no, kb_slug, revision, sheet_id, sheet_offset,
                                item=item, part_no=part_no, offset=offset, limit=limit), ensure_ascii=False)

    def drawing_sheets(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_offset: int = 0) -> str:
        """查完整图号的图页、来源、总页数、缺页和不同副本。按 next_sheet_offset 翻页。"""
        return json.dumps(fetch('sheets', drawing_no, kb_slug, revision, sheet_offset=sheet_offset), ensure_ascii=False)

    def drawing_revisions(drawing_no: str, kb_slug: str = '', revision: str = '', sheet_offset: int = 0) -> str:
        """按完整图号查已收录版本与跨页去重的修订表。修订表出现的版本未必已收录。按 next_sheet_offset 翻页。"""
        return json.dumps(fetch('revisions', drawing_no, kb_slug, revision, sheet_offset=sheet_offset), ensure_ascii=False)

    def drawing_compare(drawing_no: str, from_revision: str, to_revision: str, kb_slug: str = '',
                        sheet_number: int = 0, offset: int = 0, limit: int = ROW_LIMIT) -> str:
        """同一完整图号的两版按页次比较提取字段。可用 sheet_number 指定图框页次，按 next_offset 翻差异。"""
        return json.dumps(fetch('compare', drawing_no, kb_slug, before=from_revision, after=to_revision,
                                sheet_number=sheet_number, offset=offset, limit=limit), ensure_ascii=False)

    def drawing_views(drawing_no: str = '', view: str = '', kb_slug: str = '', revision: str = '',
                      sheet_id: int = 0, sheet_number: int = 0, view_number: int = 0, offset: int = 0) -> str:
        """在聊天中直接展示图纸视图原图。提供完整 drawing_no 或已知 sheet_id，可指定 revision、图框页次 sheet_number。
        view 可填视图标签或关键字，如 A-A、DETAIL B、剖视图。省略则展示各视图，包括无标签视图。
        未匹配时按 available_views 中的 sheet_id 和 view_number（从 1 开始）重查，清空 view。用 next_offset 翻页。"""
        return json.dumps(fetch('views', drawing_no, kb_slug, revision, sheet_id, sheet_number=sheet_number,
                                view=view, view_number=view_number, offset=offset), ensure_ascii=False)

    return [drawing_info, drawing_bom, drawing_sheets, drawing_revisions, drawing_compare, drawing_views]
