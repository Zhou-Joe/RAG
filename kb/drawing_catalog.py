"""Search and compare completed sheets within a pre-authorized set of libraries."""
from collections import defaultdict, deque
import json
import re

from django.db.models import Q

from .drawing_reader import COLUMNS, entries, identifier
from .models import Document, DrawingSheet


def drawing_libraries(libraries):
    return libraries.filter(Q(purpose='drawings') | Q(archive_policy__isnull=False)
                            | Q(parent__archive_policy__isnull=False))


def available(libraries):
    mixed = DrawingSheet.objects.filter(archive_members__status='ready').values('pk')
    return (DrawingSheet.objects.filter(Q(document__kb__purpose='drawings') | Q(pk__in=mixed),
                                        document__kb__in=libraries, document__status=Document.Status.COMPLETED)
            .exclude(data__kind='not_drawing').select_related('document__kb')
            .defer('document__md_content', 'document__html_content')
            .order_by('document__original_name', 'page', 'pk'))


def _ids(row, columns):
    values = {identifier(row.get(k, '')) for k in columns}
    return values - {'', 'NA', 'NONE', 'TBD', 'UNKNOWN', 'TABULATED', 'VARIOUS', 'SEETABLE'}


def title_ids(title):
    return _ids(title, ('drawing', 'vendor_no', 'article', 'wdc'))


def drawing_ids(sheet):
    return title_ids(sheet.data['title'])


def assembly_refs(text):
    """A compact SDL...0826/0827/0828 next-assembly reference names three assemblies."""
    # CAD letter spacing often leaves a gap between a site and its drawing code.
    text = re.sub(r'\b([A-Z]{3})\s*([A-Z]{6})\s*(\d{4})\b', r'\1\2\3', text.upper())
    prefix = ''
    for term in re.split(r'[/,;、，\s]+', text):
        key = identifier(term)
        if prefix and key.isdigit() and len(key) == 4:
            key = prefix + key
        if re.fullmatch(r'[A-Z]{6,}\d{4}', key):
            prefix = key[:-4]
        if key not in ('', 'NONE', 'TBD', 'NA', 'N', 'A'):
            yield key


def parents(sheets, query, recursive):
    """Breadth first, with a witness for each edge. No 'latest' revision inference."""
    owners = defaultdict(list)
    uses = defaultdict(list)
    children = defaultdict(list)
    final = defaultdict(list)
    for sheet in sheets:
        for key in drawing_ids(sheet):
            owners[key].append(sheet)
        for row in sheet.data['bom']:
            for key in _ids(row, ('part_no', 'drawing', 'vendor_no', 'wdc')):
                uses[key].append((sheet, 'BOM ' + row.get('item', '?'), key))
        states = sheet.data.get('assembly_status', {})
        if not states.get('next_assembly'):
            for key in assembly_refs(sheet.data['title'].get('next_assembly', '')):
                children[key].append(sheet)
        if recursive and not states.get('final_assembly'):
            for key in assembly_refs(sheet.data['title'].get('final_assembly', '')):
                for source in drawing_ids(sheet):
                    final[source].append(key)
    for key, links in children.items():
        for child in links:
            for source in drawing_ids(child):
                for parent in owners[key]:
                    uses[source].append((parent, 'Next assembly', source))
    seen = set()
    origin = identifier(query)
    pending = deque([(origin, 1)])
    for sheet in owners[origin]:
        pending.extend((alias, 1) for alias in drawing_ids(sheet))
    answers = {}
    while pending:
        key, depth = pending.popleft()
        if key in seen:
            continue
        seen.add(key)
        for sheet, reason, via in uses[key]:
            if sheet.pk in answers or origin in drawing_ids(sheet):
                continue
            sheet.match = f'{depth} · {reason} · {via}'
            answers[sheet.pk] = sheet
            if recursive:
                pending.extend((alias, depth+1) for alias in drawing_ids(sheet))
    # A final assembly alone proves neither direct use nor a level in the BOM.
    # Prefer a known chain and only add otherwise unreachable named end products.
    for via in sorted(seen):
        for key in final[via]:
            for sheet in owners[key]:
                if sheet.pk not in answers and origin not in drawing_ids(sheet):
                    sheet.match = f'Final assembly · {via}'
                    answers[sheet.pk] = sheet
    return list(answers.values())


def find(sheets, query='', mode='all'):
    if mode == 'number':
        key = identifier(query)
        return [sheet for sheet in sheets if key in drawing_ids(sheet)] if key else []
    if mode in ('parents', 'impact'):
        return parents(sheets, query, mode == 'impact') if identifier(query) else []
    terms = [identifier(term) for term in query.split() if identifier(term)]
    found = []
    for sheet in sheets:
        sheet.match = ''
        if mode == 'unreviewed' and sheet.reviewed_at:
            continue
        if mode == 'specs':
            # Component finishes belong to their BOM rows, not to the assembly.
            rows_for_bom = [row for row in sheet.data['bom'] if row.get('material') or row.get('finish')]
        else:
            rows_for_bom = []
        if mode in COLUMNS and not sheet.data[mode] and not rows_for_bom:
            continue
        rows = []
        if mode not in COLUMNS:
            rows.append(sheet.document.original_name)
        for group, _, row, _ in entries(sheet.data):
            if mode not in COLUMNS or group == mode:
                rows.append(' · '.join(row.values()))
        for row in rows_for_bom:
            rows.append('BOM ' + row.get('item', '?') + ' · ' + ' · '.join(
                row[k] for k in ('part_no', 'material', 'finish') if row.get(k)))
        if terms:
            joined = [identifier(r) for r in rows]
            if not all(any(term in r for r in joined) for term in terms):
                continue
            matching = [i for i, r in enumerate(joined) if any(term in r for term in terms)]
            sheet.match = rows[matching[-1]][:200]
        found.append(sheet)
    return found


def _flatten(sheet):
    """Pair rows by label, preserving occurrence numbers for repeated labels."""
    rows = {}
    for group, key, fields, _ in entries(sheet.data):
        if group in ('title', 'specs'):
            label = key
        else:
            columns = {'bom': ('item',), 'revisions': ('rev',), 'notes': ('number',),
                       'views': ('view',), 'dimensions': ('view', 'feature')}.get(group, ())
            label = ' · '.join(fields.get(col, '') for col in columns if fields.get(col)) or str(int(key)+1)
        suffix = 1
        slot = (group, label)
        while slot in rows:
            suffix += 1
            slot = group, f'{label} ({suffix})'
        rows[slot] = (fields, group + '.' + key)
    return rows


def compare(before, after):
    """Pair table rows by printed item/revision/feature, ignoring OCR row order and coordinates."""
    a, b = _flatten(before), _flatten(after)
    changes = []
    for group, label in sorted(a.keys() | b.keys()):
        old, _ = a.get((group, label), ({}, ''))
        new, anchor = b.get((group, label), ({}, ''))
        for col in COLUMNS[group]:
            if old.get(col) != new.get(col):
                changes.append((group, label, col, old.get(col, ''), new.get(col, ''), anchor))
    return changes


def indexed_parts(sheet, documents):
    """Use the same section boundaries for discovery and direct structured reads."""
    from .keyword_index import get_chunks
    from .drawing_reader import sheet_text
    from .pipeline import _clean_section_name, _md_for_embedding, _SECTION_HEADING
    doc = sheet.document
    if doc.kb.purpose != 'drawings':
        from .archive_tools import drawing_parts
        return drawing_parts(sheet)
    if doc.pk not in documents:
        ids = list(doc.drawing_sheets.exclude(data__kind='not_drawing').order_by('page', 'pk')
                   .values_list('pk', flat=True))
        documents[doc.pk] = ids, get_chunks(doc.kb.slug, doc.original_name, document_id=doc.pk)
    ids, chunks = documents[doc.pk]
    if sheet.pk not in ids:
        return []
    if len(ids) > 1:
        section = f'Sheet {ids.index(sheet.pk) + 1}'
    else:
        heading = _SECTION_HEADING.match(_md_for_embedding(next(sheet_text(sheet))[0]))
        section = _clean_section_name(heading.group(1)) if heading else ''
    parts = [c for c in chunks if c.get('section') == section]
    return [{**chunk, 'doc_id': str(doc.pk), 'kb_slug': doc.kb.slug,
             'source': doc.original_name, 'page_label': str(sheet.page)} for chunk in parts]


def lookup_tool(libraries, children, allowed, selection):
    def drawing_lookup(kb_slug: str, query: str = '', mode: str = 'all', offset: int = 0) -> str:
        """工程图纸库检索。mode 选 all、title、specs、bom、notes、inspection、views、dimensions、revisions。
        parents 按完整零件号或图号反查直接装配，impact 逐层查关联装配。其他模式按关键词筛选。
        返回候选，使用 kb_read_chunks、kb_select_evidence 核对与引用，按 next_offset 翻页。"""
        lib = drawing_libraries(libraries).filter(slug=kb_slug).first()
        if not lib or not allowed(lib) or offset < 0:
            return '请选择可读的工程图纸库和有效的起始位置。'
        scope = children(lib) if lib.is_folder else [lib.slug]
        sheets = available(libraries.filter(slug__in=scope))
        from .source_focus import bind_drawing
        matches = find(sheets, query[:160], mode)
        rows = []
        documents = {}
        for sheet in matches[offset:offset+10]:
            parts = indexed_parts(sheet, documents)
            terms = [identifier(t) for t in query[:160].split() if identifier(t)]
            if mode in ('parents', 'impact'):
                terms.append(sheet.match.rsplit(' · ', 1)[-1])

            def score(c):
                text = c['text']
                section_label = 'BOM' if mode in ('parents', 'impact') else mode.upper()
                clean = identifier(text)
                return (sum(t in clean for t in terms), int(section_label + ' |' in text))
            candidates = sorted(parts, key=score, reverse=True)[:2]
            group = 'title' if mode == 'number' else 'all' if mode in ('unreviewed', 'uncertain') else mode
            rows.extend(bind_drawing(sheet, candidates, group, terms=terms))
        result = json.loads(selection.discover(rows, scope, query=query, limit=20))
        from .drawing_sets import key_for
        result.update(matching_drawings=len({key_for(s) for s in matches}),
                      matching_sheets=len(matches), next_offset=offset+10 if offset+10 < len(matches) else None,
                      limit_reached=offset+10 < len(matches),
                      caution='可直接使用 AI 识别结果回答查询。关联装配为候选，不能据此确认适用性、批准状态或检验结论。')
        return json.dumps(result, ensure_ascii=False)
    return drawing_lookup
