"""Field-level citations. Persist a source identity, resolve geometry on the authorized original."""
import json
import re

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import access
from .active_fields import shows_all_fields
from .drawing_layout import row_box
from .drawing_reader import entries, entry_text, identifier
from .models import ArchiveRecord, Document
from .pdf_pages import PdfError, PdfPages, _box_text
from .provenance import load_content_list, valid_bbox
from .publication import digest


def _drawing_label(group, key, fields):
    from .drawing_views import field_label
    if group in ('title', 'specs'):
        return field_label(key)
    column = {'bom': 'item', 'revisions': 'rev', 'notes': 'number', 'views': 'view',
              'dimensions': 'callout'}.get(group)
    title = {'bom': 'BOM', 'revisions': 'Revision', 'notes': 'Note', 'views': 'View',
             'dimensions': 'Dimension', 'inspection': 'Inspection'}[group]
    return (f'{title} {fields[column]}' if fields.get(column) else f'{title} · row {int(key)+1}')[:80]


def _drawing_value(group, fields):
    if group == 'bom':
        # The option label already contains the printed item. Keep the name and
        # quantity visible on narrow screens. The preview retains all columns.
        name = fields.get('description') or fields.get('part_no') or fields.get('drawing')
        quantity = '×' + fields['qty'] if fields.get('qty') else ''
        parts = [name, quantity, fields.get('part_no') or fields.get('wdc')]
        return ' · '.join(dict.fromkeys(filter(None, parts)))[:96]
    return ' · '.join(fields.values())[:96]


def _drawing_version(sheet):
    # Review status can change without invalidating the location of an unchanged value.
    return digest(json.dumps([sheet.page, sheet.image, sheet.data], sort_keys=True))


def drawing_page(sheet):
    title = sheet.data['title']
    return {'id': f'd.{sheet.pk}.page', 'version': _drawing_version(sheet),
            'page': sheet.page, 'label': 'Sheet', 'value': title.get('drawing', '')[:96],
            'revision': title.get('revision', '')[:48], 'sheet': title.get('sheet', '')[:48]}


def view_digest(sheet):
    """Fingerprint the file used by the sheet viewer, including embedded slide images."""
    from .publication import image_source_digest
    name = f'page{sheet.page}' if sheet.document.file_type in ('pdf', 'image') else sheet.image
    return image_source_digest(sheet.document, name)


def view_region(view):
    # Legacy positions may be the text label alone. Only crop a recognized view box.
    box = valid_bbox(view.get('box'))
    if not box:
        return None
    left, top, right, bottom = box
    return [max(0, left-10), max(0, top-10), min(1000, right+10), min(1000, bottom+10)]


def bind_drawing(sheet, parts, mode, *, paths=(), terms=()):
    """Bind only rows actually present in each candidate, including overlapping indexed chunks."""
    from .pipeline import _md_for_embedding
    page = drawing_page(sheet)
    version = page['version']
    paths = set(paths)
    matched = []
    for group, key, fields, _ in entries(sheet.data):
        path = f'{group}.{key}'
        if paths:
            if path not in paths:
                continue
        elif mode == 'info':
            if group not in ('title', 'specs'):
                continue
        elif mode in ('parents', 'impact'):
            if group not in ('bom', 'title'):
                continue
        elif mode != 'all' and group != mode:
            if not (mode == 'specs' and group == 'bom' and (fields.get('material') or fields.get('finish'))):
                continue
        line = entry_text(group, fields)
        score = sum(t in identifier(line) for t in terms)
        ref = {'id': f'd.{sheet.pk}.{path}', 'version': version, 'page': sheet.page,
               'label': _drawing_label(group, key, fields), 'value': _drawing_value(group, fields)}
        matched.append((score, _md_for_embedding(line).strip(), ref))
    if terms and any(score for score, _, _ in matched):
        matched = [entry for entry in matched if entry[0]]
    for part in parts:
        lines = set(part['text'].splitlines())
        part['source_regions'] = [ref for _, line, ref in matched if line in lines]
        # Carry page context even when this chunk only supplies the drawing header.
        part['source_page'] = page
    return parts


def selected_drawing_chunk(doc, row, sheets):
    """Resolve ordinary KB text searches using the same section identity as drawing_lookup."""
    if doc.pk not in sheets:
        sheets[doc.pk] = list(doc.drawing_sheets.exclude(data__kind='not_drawing').order_by('page', 'pk'))
    items = sheets[doc.pk]
    section = re.fullmatch(r'Sheet ([1-9][0-9]{0,5})', row.get('section') or '')
    if len(items) == 1 and not section:
        sheet = items[0]
    elif section and int(section[1]) <= len(items):
        sheet = items[int(section[1])-1]
    else:
        return row
    return bind_drawing(sheet, [dict(row)], 'all')[0]


def archive_regions(source, reading):
    page = reading.get('page')
    if type(page) is not int or page < 1 or reading.get('kind') not in ('manual', 'inspection', 'certificate', 'other'):
        return []
    version = digest(source['version'] + source['digest'])
    fields = list((reading.get('fields') or {}).items())
    return [{'id': f'a.{source["part"]}.{index}', 'version': version, 'page': page,
             'label': key[:80], 'value': str(value)[:96]}
            for index, (key, value) in enumerate(fields) if value] or [
        {'id': f'a.{source["part"]}.page', 'version': version, 'page': page, 'label': reading['kind'], 'value': ''}]


def ruled_row(image, anchor):
    """A narrow OCR match can sit in one cell. Extend only between two matching printed rules."""
    import numpy as np
    from .drawing_assemblies import _runs

    width, height = image.size
    left, top, right, bottom = anchor
    if bottom-top > 38:
        return None
    x = (left+right)*width/2000
    y = (top+bottom)*height/2000
    band = max(8, round((bottom-top)*height/650))
    first = max(0, int(y)-band)
    ink = np.asarray(image.crop((0, first, width, min(height, int(y)+band))).convert('L')) < 205
    rules = []
    for i in np.flatnonzero(ink.mean(axis=1) > .15):
        for a, b in _runs(ink[i]):
            if b-a > .15*width and a < x < b:
                rules.append((int(i)+first, a, b))
    above = [r for r in rules if r[0] < y]
    below = [r for r in rules if r[0] > y]
    if not above or not below:
        return None
    (y0, a, b), (y1, c, d) = above[-1], below[0]
    if (abs(a-c)+abs(b-d) > .025*width or abs((y0+y1)/2-y) > .27*(y1-y0)
            or not .65*(bottom-top) < 1000*(y1-y0)/height < 2.9*(bottom-top)):
        return None
    return [1000*max(a, c)/width, 1000*y0/height, 1000*min(b, d)/width, 1000*y1/height]


def drawing_box(sheet, path, fields, estimate):
    box = valid_bbox(sheet.data.get('positions', {}).get(path))
    estimate = valid_bbox(estimate)
    if path.startswith('views.') and estimate:
        box = None  # A legacy text anchor may point to the caption rather than the view.
    if path.startswith(('bom.', 'revisions.')) and sheet.document.file_type == 'pdf':
        try:
            with PdfPages(sheet.document.file.path) as pdf:
                if not box:
                    values = [v for v in fields.values() if len(identifier(v)) >= 4]
                    anchors = [b for b in pdf.text_boxes(sheet.page-1, values) if valid_bbox(b)] if values else []
                    box = next((a for a in anchors if any(b is not a and b[1] < a[3] and b[3] > a[1]
                                                         for b in anchors)), None)
                if box:
                    row = row_box(pdf.text_runs(sheet.page-1), box, fields)
                    if row:
                        return row, 'row'
        except (OSError, PdfError, IndexError, ValueError):
            pass
    if box and path.startswith(('bom.', 'revisions.')) and sheet.document.file_type == 'image':
        from .drawing_reader import open_image
        try:
            row = ruled_row(open_image(sheet.document.file.path), box)
            if row:
                return row, 'row'
        except (OSError, ValueError):
            pass
    if box:
        return box, 'region'
    if estimate and (path.startswith('views.') or (estimate[2]-estimate[0])*(estimate[3]-estimate[1]) < 400000):
        return estimate, 'estimated'
    return None, 'page'


def _drawing_sheet(doc, pk, version, user):
    from .drawing_views import scope
    slug = (doc.kb.parent or doc.kb).slug
    _, sheets = scope(user, slug)
    sheet = get_object_or_404(sheets, pk=pk, document=doc)
    if _drawing_version(sheet) != version:
        raise Http404
    if doc.kb.purpose != 'drawings' and not ArchiveRecord.objects.filter(
            document=doc, status='ready', sheets=sheet, source_digest=digest(doc.md_content)).exists():
        raise Http404
    return slug, sheet


def _drawing(doc, pk, path, version, user):
    slug, sheet = _drawing_sheet(doc, pk, version, user)
    page = sheet.page-1
    data = {'source_pages': [page], 'image_url': reverse('kb:drawing_source', args=[slug, pk]) + '?v=' + version,
            'original_url': reverse('kb:drawing_detail', args=[slug, pk]) + ('' if path == 'page' else '#' + path),
            'reviewed': bool(sheet.reviewed_at), 'blocks': [], 'location_precision': 'page', 'quote': ''}
    if path == 'page':
        return data
    for group, key, fields, estimate in entries(sheet.data):
        if path == group + '.' + key:
            box, precision = drawing_box(sheet, path, fields, estimate)
            data['quote'] = ' · '.join(f'{k.replace("_", " ")} = {v}' for k, v in fields.items())
            if box:
                data['blocks'] = [{'page': page, 'bbox': box, 'kind': group}]
                data['location_precision'] = precision
            return data
    raise Http404


def _stored_box(doc, index, block):
    from .ocr_geometry import cached_boxes, layout_revision
    box = valid_bbox(block.get('bbox'))
    if box or not doc.file:
        return box
    revision = layout_revision(doc.pk, doc.file.path)
    if revision:
        return (cached_boxes(doc.pk, block['page_idx'], revision) or {}).get(str(index))
    return None


def _occurrences(text, needle):
    # Do not mark 12.5 as if it were the full reading 12.50 or 112.5.
    left = r'(?<![\d.])' if needle[0].isdigit() else ''
    right = r'(?!\d|\.\d)' if needle[-1].isdigit() else ''
    return len(re.findall(left + re.escape(needle) + right, text))


def _locate_value(doc, pages, value):
    """Require one literal occurrence in the section. Never infer a cell from a repeated value."""
    from .ocr_geometry import block_label
    needle = _box_text(value)
    if len(needle) < 3:
        return None
    matches = []
    for index, block in enumerate(load_content_list(doc.pk) or ()):
        if not isinstance(block, dict) or block.get('page_idx') not in pages:
            continue
        count = _occurrences(_box_text(block_label(block)), needle)
        if count:
            if matches or count > 1:
                return None
            matches.append((block['page_idx'], _stored_box(doc, index, block)))
    # With no OCR match, bound the number of pages opened per preview.
    if matches or len(pages) <= 24:
        try:
            with PdfPages(doc.file.path) as pdf:
                found = []
                for page in (pages if len(pages) <= 24 else [matches[0][0]]):
                    text = _box_text(pdf.page_text(page))
                    count = _occurrences(text, needle)
                    if count > 1:
                        return None
                    if count:
                        if found:
                            return None
                        found.append((page, valid_bbox(pdf.text_boxes(page, [value])[0])))
                if found and matches and found[0][0] != matches[0][0]:
                    return None
                if found and (found[0][1] or not matches):
                    return found[0]
        except (OSError, PdfError, IndexError, ValueError):
            pass
    return matches[0] if matches else None


def _archive(doc, part, key, version, user):
    from .archive_tools import _chunks, reader_projects
    record = get_object_or_404(ArchiveRecord, document=doc, status='ready', source_digest=digest(doc.md_content))
    for row in _chunks(record, doc, project_ids=reader_projects(doc, user)):
        ref = row['archive_source']
        if ref['part'] != part:
            continue
        reading = json.loads(row['text'])['reading']
        if not any(r['id'] == f'a.{part}.{key}' and r['version'] == version for r in archive_regions(ref, reading)):
            raise Http404
        value = str(list(reading['fields'].values())[int(key)]) if key != 'page' else ''
        first = reading['page'] - 1
        end = reading.get('end') or first+1
        if type(end) is not int or not first < end <= first+10000:
            raise Http404
        pages = range(first, end)
        found = _locate_value(doc, pages, value) if value and doc.file_type == 'pdf' else None
        page, box = found or (first, None)
        return {'source_pages': list(pages), 'initial_page': page, 'quote': value, 'reviewed': False,
                'original_url': reverse('kb:document_html', args=[doc.pk]) + f'?page={page+1}',
                'has_pdf': doc.file_type == 'pdf', 'location_precision': 'region' if box else 'page',
                'blocks': [{'page': page, 'bbox': box, 'kind': 'text'}] if box else []}
    raise Http404


def _passage(doc, request, unit, version):
    from .document_outline import document_index, passage_source, source_query
    from .publication import _outline_visible
    if doc.file_type != 'pdf' or not _outline_visible(doc, request.user, {}):
        raise Http404
    index = document_index(doc)
    if index['revision'] != version or unit >= len(index['units']):
        raise Http404
    part = index['units'][unit]
    quote = request.GET.get('h', '')[:160]
    if not part['page'] or quote not in part['text']:
        raise Http404
    ref = passage_source(index, unit, quote)
    page = part['page'] - 1
    selected = ref['block']
    ids = {i for _, _, i in part['blocks'] if selected is None or i == selected}
    boxes = []
    if not quote or selected is not None:
        for i, block in enumerate(load_content_list(doc.pk) or ()):
            if i in ids and block.get('page_idx') == page and (box := _stored_box(doc, i, block)):
                boxes.append({'page': page, 'bbox': box, 'kind': block.get('type')})
    if quote and not boxes:
        hit = _locate_value(doc, [page], quote)
        if hit and hit[1]:
            boxes.append({'page': page, 'bbox': hit[1], 'kind': 'text'})
    return {'source_pages': [page], 'has_pdf': True, 'quote': quote or part['text'][:800],
            'original_url': reverse('kb:document_html', args=[doc.pk]) + '?' + source_query(dict(ref, quote=quote)),
            'location_precision': 'region' if boxes else 'page', 'blocks': boxes}


@login_required
@never_cache
@require_GET
def preview(request, doc_id):
    doc = get_object_or_404(Document.objects.select_related('kb__parent'), pk=doc_id, status='completed')
    if not access.kb_accessible(request.user, doc.kb) or not shows_all_fields(doc.kb) or doc.uses_spreadsheet_rows:
        raise Http404
    target = request.GET.get('target', '')
    version = request.GET.get('v', '')
    if re.fullmatch(r'd\.\d{1,18}\.(?:page|[a-z]+\.[a-z_0-9]+)', target):
        _, pk, path = target.split('.', 2)
        if 'image' in request.GET:
            from .drawing_views import render_source
            match = re.fullmatch(r'views\.(\d{1,6})', path)
            if not match:
                raise Http404
            _, sheet = _drawing_sheet(doc, int(pk), version, request.user)
            index = int(match[1])
            views = sheet.data['views']
            if index >= len(views) or not (region := view_region(views[index])):
                raise Http404
            if request.GET['image'] != view_digest(sheet):
                raise Http404
            return render_source(sheet, region)
        data = _drawing(doc, int(pk), path, version, request.user)
    elif re.fullmatch(r'p\.\d{1,9}', target):
        data = _passage(doc, request, int(target[2:]), version)
    elif re.fullmatch(r'a\.\d{1,6}\.(?:\d{1,5}|page)', target):
        _, part, key = target.split('.')
        data = _archive(doc, int(part), key, version, request.user)
    else:
        raise Http404
    pages = data['source_pages']
    return JsonResponse({'ok': True, 'source': doc.original_name, 'doc_id': str(doc.pk),
                         'pages': [pages[0], pages[-1]], 'page_label': str(pages[0]+1), **data})
