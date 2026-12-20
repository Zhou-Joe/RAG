"""Session-authenticated companion endpoints. Ingestion uses the same services as the website."""
import uuid

from django.db import transaction
from django.db.models import F
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import access
from .ingestion import document_progress
from .models import DesktopUpload, Document
from .tracker_archives import is_zip
from .tracker_items import accepts_items
from .views import _create_manual_document


def error(message, status):
    return JsonResponse({'message': message}, status=status)


def libraries_for(user):
    return access.file_upload_libraries().filter(parent=None, pk__in=access.uploadable_kbs(user))


def signed_in(request):
    if not access.can_use_kbs(request.user):
        return error('请先登录 EnGenie。', 401)
    if request.headers.get('X-EnGenie-User', str(request.user.pk)) != str(request.user.pk):
        return error('登录账号已变更，请使用确认上传时的账号。', 403)


@never_cache
@require_GET
def libraries(request):
    denied = signed_in(request)
    if denied is not None:
        return denied
    rows = (libraries_for(request.user).select_related('tracker').annotate(has_feeds=F('has_feed'), cloud_id=F('sharepoint_source__pk'))
            .only('slug', 'name', 'purpose', 'visibility', 'category', 'table_query', 'tracker__enabled')
            .order_by('name', 'pk'))
    choices = []
    for kb in rows:
        tracker = getattr(kb,'tracker',None)
        purpose = kb.purpose
        if not purpose:
            if kb.cloud_id:
                purpose = 'sharepoint'
            elif kb.table_query:
                purpose = 'spreadsheets'
            elif tracker and tracker.enabled:
                purpose = 'records'
            else:
                purpose = 'documents'
        choices.append({'slug':kb.slug, 'name':kb.name, 'purpose':purpose, 'visibility':kb.visibility,
                        'split_pdf_reports':not kb.table_query and kb.purpose not in ('gallery', 'drawings'),
                        'group_records':accepts_items(kb,tracker,has_feeds=kb.has_feeds)})
    return JsonResponse({'user': str(request.user.pk), 'username': request.user.get_username(),
                         'csrf': get_token(request), 'libraries': choices})


@require_POST
def upload(request, slug, key, grouped=False):
    from .pipeline import process_document_async
    from .tracker_items import upload as upload_item

    denied = signed_in(request)
    if denied is not None:
        return denied
    kb = libraries_for(request.user).filter(slug=slug).first()
    if not kb:
        return error('知识库不存在或已失去上传权限。', 403)
    try:
        with transaction.atomic():
            receipt, created = DesktopUpload.objects.get_or_create(pk=key, defaults={'user': request.user, 'kb': kb})
            if receipt.user_id != request.user.pk or receipt.kb_id != kb.pk:
                return error('上传标识已使用。', 409)
            if created:
                files = request.FILES.getlist('file')
                if not files:
                    raise ValueError('请选择要上传的文件。')
                if grouped and (len(files) < 2 or request.POST.get('file_count') != str(len(files))):
                    raise ValueError('收到的文件数量与确认的记录不一致，请重新上传。')
                if not grouped and len(files) != 1:
                    raise ValueError('请选择登记方式。')
                split_reports = request.POST.get('split_pdf_reports') == '1'
                if grouped or is_zip(files[0]):
                    if split_reports:
                        raise ValueError('请分别上传需要按报告拆分的 PDF。')
                    options = {'tracker_upload_key': str(key)}
                    if 'spreadsheet_modes' in request.POST:
                        options['spreadsheet_modes'] = request.POST['spreadsheet_modes']
                    if grouped:
                        options.update(record_mode='group', item_name=request.POST.get('item_name', ''))
                    items = upload_item(kb, request.user, files, options, None)
                    ids = Document.objects.filter(tracker_item_id__in=items).order_by('created_at', 'pk').values_list('pk', flat=True)
                    receipt.document_ids = [str(pk) for pk in ids]
                else:
                    doc = _create_manual_document(kb, files[0], request.user, split_pdf_reports=split_reports,
                                                  spreadsheet_mode=request.POST.get("spreadsheet_mode", ""))
                    receipt.document_ids = [str(doc.pk)]
                    transaction.on_commit(lambda: process_document_async(doc.pk))
                receipt.save(update_fields=['document_ids'])
    except ValueError as exc:
        return error(str(exc), 400)
    return JsonResponse({'id': str(receipt.pk)}, status=201 if created else 200)


def documents_for(request, ids):
    return Document.objects.filter(pk__in=ids, uploaded_by=request.user).filter(access.kb_q(request.user, 'kb__'))


def ingestion_state(ids, docs):
    members = [docs.get(pk) for pk in ids]
    if not members or any(doc is None or doc.status == Document.Status.SUPERSEDED for doc in members):
        return {'state': 'unavailable', 'detail': '文件已移除或无法访问。'}
    failed = next((doc for doc in members if doc.status == Document.Status.FAILED), None)
    if failed:
        return {'state': 'failed', 'detail': failed.original_name + ' · ' + failed.error_msg[:180]}
    active = next((doc for doc in members if doc.status != Document.Status.COMPLETED), None)
    if not active:
        return {'state': 'done', 'percent': 100, 'detail': '已入库'}
    percent = sum(document_progress(doc) for doc in members) // len(members)
    return {'state': 'processing', 'percent': percent, 'detail': active.stage_detail or active.get_status_display()}


@never_cache
@require_GET
def progress(request):
    denied = signed_in(request)
    if denied is not None:
        return denied
    try:
        keys = [uuid.UUID(value) for value in request.GET.getlist('id')]
        if not 1 <= len(keys) <= 50:
            raise ValueError
    except ValueError:
        return error('进度查询参数无效。', 400)
    receipts = list(DesktopUpload.objects.filter(user=request.user, pk__in=keys)
                    .filter(access.kb_q(request.user, 'kb__')).values_list('pk', 'document_ids'))
    ids = {pk for _, members in receipts for pk in members}
    docs = {str(d.pk): d for d in documents_for(request, ids).only('pk', 'status', 'original_name', 'error_msg', 'stage_detail')}
    return JsonResponse({'uploads': {str(key): ingestion_state(members, docs) for key, members in receipts}})


@require_POST
def retry(request, slug, key):
    from .pipeline import process_document_async
    denied = signed_in(request)
    if denied is not None:
        return denied
    receipt = DesktopUpload.objects.filter(pk=key, user=request.user, kb__slug=slug,
                                           kb__in=libraries_for(request.user)).first()
    if not receipt:
        return error('无法重试这次上传。', 404)
    docs = documents_for(request, receipt.document_ids).filter(status=Document.Status.FAILED)
    with transaction.atomic():
        first = docs.values_list('pk', flat=True).first()
        if first and docs.update(status=Document.Status.PENDING, error_msg='', stage_detail='排队中', updated_at=timezone.now()):
            transaction.on_commit(lambda: process_document_async(first))
    return JsonResponse({'id': str(key)})
