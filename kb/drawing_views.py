"""Permission-scoped drawing register, source evidence and review actions."""
import re
from io import BytesIO

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import access, drawing_sets
from .drawing_catalog import assembly_refs, available, compare, drawing_libraries, find
from .drawing_reader import COLUMNS, checks, entries, open_image
from .models import Document, KnowledgeBase

GROUPS = {'title': '图框', 'specs': '材料与表面处理', 'revisions': '修订记录', 'bom': '物料明细',
          'notes': '图纸注释', 'views': '视图与气泡编号', 'dimensions': '尺寸与公差', 'inspection': '检验要求'}
MODES = {'all': '全部字段', 'number': '精确图号或编号', 'parents': '直接使用位置', 'impact': '逐层追溯装配', 'unreviewed': 'AI 已识别',
         'missing': '缺页', 'variants': '同页不同来源', 'uncertain': '图号或页次不明', **GROUPS}


def scope(user, slug):
    kb = get_object_or_404(drawing_libraries(KnowledgeBase.objects.all()), slug=slug)
    if not access.kb_accessible(user, kb):
        raise Http404
    libs = kb.children.filter(is_folder=False) if kb.is_folder else KnowledgeBase.objects.filter(pk=kb.pk)
    return kb, available(libs.filter(access.visible_q(user)))


@login_required
@never_cache
@require_GET
def register(request, slug):
    kb, sheets = scope(request.user, slug)
    mode = request.GET.get('mode', 'all')
    if mode not in MODES:
        return HttpResponseBadRequest()
    query = request.GET.get('q', '').strip()[:160]
    items = list(sheets)
    drawings = drawing_sets.register(items)
    versions = [v for drawing in drawings.values() for v in drawing.versions]
    matches = {}
    for sheet in find(items, query, mode):
        key = drawing_sets.key_for(sheet)
        if key in matches:
            continue
        drawing = drawings[key]
        v = drawing.versions[0] if mode == 'all' and not query else drawing.version_for(sheet)
        if ((mode == 'missing' and not v.missing) or (mode == 'variants' and not v.variants)
                or (mode == 'uncertain' and not (v.unidentified or (not v.complete and not v.missing)))):
            continue
        target = sheet if query or mode == 'unreviewed' else v.primary
        matches[key] = {'drawing': drawing, 'version': v, 'target': target, 'match': sheet.match}
    page = Paginator(list(matches.values()), 50).get_page(request.GET.get('page'))
    return render(request, 'kb/drawings.html', {
        'kb': kb, 'can_manage': access.can_manage_kb(request.user, kb), 'modes': MODES.items(),
        'query': query, 'mode': mode, 'page': page, 'count': len(drawings),
        'multiple_versions': len(versions) > len(drawings),
        'page_count': sum(v.count for v in versions), 'source_count': len(items),
        'pending': sum(any(not v.reviewed for v in d.versions) for d in drawings.values()),
        'incomplete': sum(any(v.missing for v in d.versions) for d in drawings.values()),
        'bom_count': sum(v.bom_count for v in versions),
    })


def field_label(key):
    labels = {'wdc': 'WDC number', 'drawing': 'Drawing number', 'vendor_no': 'Vendor number',
              'article': 'Article number', 'part_no': 'Part number', 'qty': 'Quantity',
              'rev': 'Revision', 'release': 'Release / ECF'}
    return labels.get(key, key.replace('_', ' ').capitalize())


def sections(sheet):
    groups = {}
    positions = sheet.data.get('positions', {})
    bom = sheet.data['bom']
    if sheet.document.file_type == 'pdf' and any(
            f'bom.{i}' not in positions and not row.get('box') for i, row in enumerate(bom)):
        # Existing sheets may have only the longest (often repeated) grade as a locator.
        from .drawing_layout import pdf_rows
        from .pdf_pages import PdfError, PdfPages
        try:
            with PdfPages(sheet.document.file.path) as pdf:
                positions = {**positions, **pdf_rows(pdf, sheet.page-1, bom)}
        except (OSError, PdfError, IndexError, ValueError):
            pass
    statuses = sheet.data.get('assembly_status', {})
    items = list(entries(sheet.data))
    for key in ('next_assembly', 'final_assembly'):
        if statuses.get(key) and not sheet.data['title'].get(key):
            items.append(('title', key, {key: ''}, None))
    for group, key, fields, estimate in items:
        path = group + '.' + key
        measured = positions.get(path) if group != 'views' or not estimate else None
        box = measured or estimate
        record = {'key': key, 'path': path, 'fields': [(k, field_label(k), v) for k, v in fields.items()],
                  'box': ','.join(map(str, box)) if box else '', 'estimated': not measured,
                  'links': [], 'editable': []}
        if group in ('title', 'specs'):
            record['editable'] = record['fields']
        else:
            record['editable'] = [(k, field_label(k), fields.get(k, '')) for k in COLUMNS[group]]
        if group == 'title' and key in ('next_assembly', 'final_assembly'):
            record['state'] = statuses.get(key)
            if not record['state']:
                record['targets'] = list(dict.fromkeys(assembly_refs(fields[key])))
        if group == 'views':
            record['links'] = [('bom.' + str(i), item['item']) for i, item in enumerate(sheet.data['bom'])
                               if item.get('item') in re.split(r'[,，;\s]+', fields.get('balloons', ''))]
        if group == 'specs' and key == 'finish':
            finish = fields['finish']
            refs = (re.findall(r'\d+', finish) if re.fullmatch(r'[\d\s,，;]+', finish)
                    else re.findall(r'(?:\[|［|\(|\bnote\s*#?\s*|注\s*)(\d+)\b', finish, re.I))
            record['links'] = [('notes.' + str(i), row['number']) for i, row in enumerate(sheet.data['notes'])
                               if row.get('number') in refs]
        groups.setdefault(group, []).append(record)
    return [(name, GROUPS[name], groups[name]) for name in GROUPS if name in groups]


@login_required
@never_cache
@require_GET
def detail(request, slug, pk):
    kb, sheets = scope(request.user, slug)
    ids = drawing_sets.related_ids(sheets, sheet_id=pk)
    items = list(sheets.filter(pk__in=ids).select_related('reviewed_by'))
    sheet = next((s for s in items if s.pk == pk), None)
    if not sheet:
        raise Http404
    drawing = drawing_sets.register(items)[drawing_sets.key_for(sheet)]
    version = drawing.version_for(sheet)
    slot = version.slot_for(sheet)
    versions = [s for v in drawing.versions for s in v.sources if s != sheet and
                (s in slot.sources or v != version and s.printed_number == sheet.printed_number)]
    other = request.GET.get('compare_revision')
    baseline = next((v for v in drawing.versions if str(v.primary.pk) == other and v != version), None)
    if other and not baseline:
        raise Http404
    summary = [(group, GROUPS[group], rows) for group, rows in version.groups.items() if rows]
    base = request.GET.get('compare')
    previous = next((s for s in versions if str(s.pk) == base), None)
    if base and not previous:
        raise Http404
    differences = compare(previous, sheet) if previous else []
    return render(request, 'kb/drawing_detail.html', {
        'drawing': drawing, 'version': version, 'slot': slot, 'summary': summary, 'baseline': baseline,
        'revision_changes': list(drawing_sets.compare_versions(baseline, version)) if baseline else [],
        'kb': kb, 'sheet': sheet, 'title': sheet.data['title'], 'groups': sections(sheet),
        'missing': [(group + '.' + k, k, field_label(k)) for group in ('title', 'specs')
                    for k in COLUMNS[group] if not sheet.data[group].get(k)
                    and not sheet.data.get('assembly_status', {}).get(k)],
        'warnings': checks(sheet.data), 'versions': versions, 'previous': previous, 'changes': differences,
        'changed': {change[-1] for change in differences}, 'can_manage': access.can_manage_kb(request.user, kb),
        'can_review': access.can_manage_kb(request.user, kb) and access.can_manage_kb(request.user, sheet.document.kb),
    })


@login_required
@never_cache
@require_GET
def source(request, slug, pk):
    _, sheets = scope(request.user, slug)
    sheet = get_object_or_404(sheets, pk=pk)
    if 'v' in request.GET:
        from .source_focus import _drawing_version
        if request.GET['v'] != _drawing_version(sheet):
            raise Http404
    return render_source(sheet)


def render_source(sheet, region=None):
    from .pdf_pages import PdfPages, PdfError
    from .pipeline import doc_image_dir, _DOC_IMG_NAME_RE
    doc = sheet.document
    try:
        if doc.file_type == 'pdf':
            with PdfPages(doc.file.path) as pdf:
                image = pdf.render(sheet.page-1, image_format='PNG', max_side=2000 if region else 3600,
                                   region=region)
        else:
            if not _DOC_IMG_NAME_RE.fullmatch(sheet.image):
                raise Http404
            path = doc.file.path if doc.file_type == 'image' else doc_image_dir(doc.pk) / sheet.image
            stream = BytesIO()
            original = open_image(path)
            if region:
                original = original.crop(tuple(value*size/1000 for value, size in zip(region, original.size*2)))
                original.thumbnail((2000, 2000))
            original.save(stream, format='PNG')
            image = stream.getvalue()
    except (OSError, IndexError, PdfError, ValueError) as exc:
        raise Http404 from exc
    return HttpResponse(image, content_type='image/png')


@login_required
@require_POST
@transaction.atomic
def review(request, slug, pk):
    kb, sheets = scope(request.user, slug)
    sheet = get_object_or_404(sheets.select_for_update(), pk=pk)
    if not access.can_manage_kb(request.user, kb) or not access.can_manage_kb(request.user, sheet.document.kb):
        raise Http404
    if request.POST.get('version') != sheet.updated_at.isoformat():
        return HttpResponse('图纸已更新，请刷新页面。', status=409)
    action = request.POST.get('action')
    if action in ('review', 'reopen'):
        sheet.reviewed_at = timezone.now() if action == 'review' else None
        sheet.reviewed_by = request.user if action == 'review' else None
        sheet.save(update_fields=['reviewed_by', 'reviewed_at', 'updated_at'])
    elif action == 'correct':
        from .pipeline import process_document_async
        group, _, key = request.POST.get('path', '').partition('.')
        if group not in COLUMNS:
            return HttpResponseBadRequest()
        data = sheet.data
        if group in ('title', 'specs') and key in COLUMNS[group]:
            fields = (key,)
            row = data[group]
        elif group not in ('title', 'specs') and key.isdecimal() and len(key) < 8 and int(key) < len(data[group]):
            fields = COLUMNS[group]
            row = data[group][int(key)]
        else:
            return HttpResponseBadRequest()
        if any(k not in request.POST or len(request.POST[k]) > 2500 for k in fields):
            return HttpResponseBadRequest()
        for k in fields:
            value = ' '.join(request.POST[k].split())
            if value:
                row[k] = value
            else:
                row.pop(k, None)
        if not any(row.get(k) for k in fields):
            return HttpResponseBadRequest()
        if group == 'title' and key in ('next_assembly', 'final_assembly'):
            data.get('assembly_status', {}).pop(key, None)
        else:
            data.get('positions', {}).pop(group + '.' + key, None)
        sheet.reviewed_at = sheet.reviewed_by = None
        sheet.save()
        doc = sheet.document
        if doc.kb.purpose != 'drawings':
            # Corrections to a derived drawing must never replace a manual's source text.
            return redirect('kb:drawing_detail', slug=slug, pk=pk)
        if doc.kb.documents.exclude(pk=doc.pk).filter(original_name=doc.original_name).exists():
            raise Http404
        Document.objects.filter(pk=doc.pk).update(
            status=Document.Status.PENDING, md_content='', html_content='', html_built_at=None,
            stage_detail='图纸已更正，等待重建索引', updated_at=timezone.now())
        transaction.on_commit(lambda: process_document_async(doc.pk))
        return redirect('kb:manage_detail', slug=slug)
    else:
        return HttpResponseBadRequest()
    return redirect('kb:drawing_detail', slug=slug, pk=pk)
