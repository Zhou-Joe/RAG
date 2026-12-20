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

from . import access
from .drawing_catalog import assembly_refs, available, compare, drawing_ids, find
from .drawing_reader import COLUMNS, checks, entries, open_image
from .models import Document, KnowledgeBase

GROUPS = {'title': '图框', 'specs': '材料与表面处理', 'revisions': '修订记录', 'bom': '物料明细',
          'notes': '图纸注释', 'views': '视图与气泡编号', 'dimensions': '尺寸与公差', 'inspection': '检验要求'}
MODES = {'all': '全部字段', 'number': '精确图号或编号', 'parents': '直接使用位置', 'impact': '逐层追溯装配', 'unreviewed': '待复核', **GROUPS}


def scope(user, slug):
    kb = get_object_or_404(KnowledgeBase, slug=slug, purpose='drawings')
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
    matches = find(items, query, mode)
    page = Paginator(matches, 50).get_page(request.GET.get('page'))
    for sheet in page:
        sheet.issues = len(checks(sheet.data))
    return render(request, 'kb/drawings.html', {
        'kb': kb, 'can_manage': access.can_manage_kb(request.user, kb), 'modes': MODES.items(),
        'query': query, 'mode': mode, 'page': page, 'count': len(items),
        'pending': sum(not s.reviewed_at for s in items),
        'bom_count': sum(len(s.data['bom']) for s in items),
    })


def field_label(key):
    labels = {'wdc': 'WDC number', 'drawing': 'Drawing number', 'vendor_no': 'Vendor number',
              'article': 'Article number', 'part_no': 'Part number', 'qty': 'Quantity',
              'rev': 'Revision', 'release': 'Release / ECF'}
    return labels.get(key, key.replace('_', ' ').capitalize())


def sections(sheet):
    groups = {}
    positions = sheet.data.get('positions', {})
    statuses = sheet.data.get('assembly_status', {})
    items = list(entries(sheet.data))
    for key in ('next_assembly', 'final_assembly'):
        if statuses.get(key) and not sheet.data['title'].get(key):
            items.append(('title', key, {key: ''}, None))
    for group, key, fields, estimate in items:
        path = group + '.' + key
        box = positions.get(path) or estimate
        record = {'key': key, 'path': path, 'fields': [(k, field_label(k), v) for k, v in fields.items()],
                  'box': ','.join(map(str, box)) if box else '', 'estimated': path not in positions,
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
    sheet = get_object_or_404(sheets.select_related('reviewed_by'), pk=pk)
    ids = drawing_ids(sheet)
    versions = [s for s in sheets.exclude(pk=pk) if ids & drawing_ids(s)]
    base = request.GET.get('compare')
    previous = next((s for s in versions if str(s.pk) == base), None)
    if base and not previous:
        raise Http404
    differences = compare(previous, sheet) if previous else []
    return render(request, 'kb/drawing_detail.html', {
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
    from .pdf_pages import PdfPages, PdfError
    from .pipeline import doc_image_dir, _DOC_IMG_NAME_RE
    _, sheets = scope(request.user, slug)
    sheet = get_object_or_404(sheets, pk=pk)
    doc = sheet.document
    try:
        if doc.file_type == 'pdf':
            with PdfPages(doc.file.path) as pdf:
                image = pdf.render(sheet.page-1, image_format='PNG', max_side=3600)
        else:
            if not _DOC_IMG_NAME_RE.fullmatch(sheet.image):
                raise Http404
            path = doc.file.path if doc.file_type == 'image' else doc_image_dir(doc.pk) / sheet.image
            stream = BytesIO()
            open_image(path).save(stream, format='PNG')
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
