import hashlib
import json
import secrets
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import Http404,HttpResponse,JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET,require_POST
from .models import ConnectorDraft,FeedReportDelivery,FeedReportPlan,KnowledgeFeed
from . import access
from . import feed_reports as reports
from .report_sources import plan_source, report_plan, scope_accessible

@login_required
@require_POST
def configure(request,feed_id):
    try:
        feed=get_object_or_404(KnowledgeFeed,pk=feed_id);reports.require_feed(request.user,feed)
        reports.remember_request_site(request.user,feed,request)
        reports.configure(request.user,feed,json.loads(request.body))
        return JsonResponse({'ok':True,'report':reports.summary(feed)})
    except (ValueError,TypeError,AttributeError) as exc:return JsonResponse({'ok':False,'error':str(exc)},status=400)

@login_required
@require_POST
def schedule_control(request,feed_id):
    from . import report_controls
    feed=get_object_or_404(KnowledgeFeed.objects.select_related('kb'),pk=feed_id)
    if not access.can_edit_feed(request.user,feed):return JsonResponse({'ok':False,'error':'仅此自动任务的创建者可编辑配置。'},status=403)
    try:return JsonResponse(report_controls.change(request.user,feed,json.loads(request.body)))
    except (ValueError,TypeError,AttributeError) as exc:return JsonResponse({'ok':False,'error':str(exc)},status=400)

@login_required
@require_GET
def configuration(request,feed_id):
    try:
        feed=get_object_or_404(KnowledgeFeed,pk=feed_id);reports.require_feed(request.user,feed)
        return JsonResponse({'ok':True,'report':reports.summary(feed)})
    except ValueError as exc:return JsonResponse({'ok':False,'error':str(exc)},status=403)

@login_required
@require_POST
def test_send(request,job_id):
    try:
        with transaction.atomic():
            job=get_object_or_404(ConnectorDraft,pk=job_id,user=request.user)
            if job.status not in ('ready','enabled','revised') or job.spec.get('kind')!='report' or not job.preview.get('valid'):raise ValueError('请先生成并查看报告预览。')
            feed=reports.source_feed(job);access.require_feed_builder(request.user,feed);reports.remember_request_site(request.user,feed,request);data=json.loads(request.body or '{}')
            key=data.get('request_key')
            if not isinstance(key,str) or not 8<=len(key)<=100:raise ValueError('请使用有效的发送请求编号。')
            plan=report_plan(feed,create_for=request.user)
        selection=reports.delivery_selection(job, plan=plan)
        delivery=reports.send(plan,spec=job.spec,selection=selection,request_key='test:'+str(job.pk)+':'+key)
        if delivery is None:
            return JsonResponse({'ok':False,'error':'投递计划已变更，请刷新后再操作。'},status=409)
        skipped = delivery.status == 'skipped'
        desktop_ready = hasattr(delivery, 'desktop_notice')
        selected = reports.select_destination(reports.destination(plan), selection).get('kind')
        if selected == 'wechat':
            from .wechat_reports import WAITING, DEFERRED
            if delivery.status in (WAITING, 'accepted'):
                message = DEFERRED if delivery.status == WAITING else '报告已送达桌面，微信已接收通知请求。'
                return JsonResponse({'ok':True, 'status':delivery.status, 'error':'',
                                     'desktop_delivered':desktop_ready, 'message':message})
        message = ('当前数据未满足触发条件，本次未发送。' if skipped else
                   '报告已投递到桌面收件箱。' if selected == 'desktop' else '桌面收件箱已收到报告，M365 工作流已接收请求。')
        if delivery.status not in ('accepted', 'skipped'):
            message = ('桌面收件箱已收到报告。' if desktop_ready else '') + delivery.error
        return JsonResponse({'ok':delivery.status in ('accepted', 'skipped'),'status':delivery.status,'error':message if desktop_ready and delivery.error else delivery.error,
            'desktop_delivered':desktop_ready,'message':message},
            status=200 if delivery.status in ('accepted', 'skipped') else 400)
    except FeedReportPlan.DoesNotExist:
        return JsonResponse({'ok':False,'error':'投递计划已变更，请刷新后再操作。'},status=409)
    except (ValueError,TypeError,AttributeError) as exc:
        return JsonResponse({'ok':False,'error':str(exc)},status=400)

@login_required
@require_GET
def preview_download(request,job_id):
    job=get_object_or_404(ConnectorDraft,pk=job_id,user=request.user)
    try:
        feed=reports.source_feed(job)
        if job.spec.get('kind')!='report':raise ValueError('此任务没有报告。')
        if job.preview.get('tracker_scope') and not scope_accessible(feed, job.preview['tracker_scope']):
            raise ValueError('原报告的数据可见范围已变更，请重新预览。')
        spec=reports.normalize(job.spec,feed,legacy=True);audit={};headers,rows=reports.table(feed,spec,as_of=reports.preview_time(spec),allow_empty=True,diagnostics=audit)
        if request.GET.get('format')=='html':
            from .report_presentation import render_html_report
            if not spec.get('digest',{}).get('enabled'):raise ValueError('请先启用 EnGenie Digest 并生成预览。')
            digest=job.preview.get('digest_preview') or {}
            if not digest.get('text'):raise ValueError('摘要预览尚未生成，请返回 EnGenie 重新预览。')
            if reports.report_fingerprint(headers,rows)!=digest.get('report_fingerprint'):
                raise ValueError('报告数据已变化，请重新生成摘要预览。')
            content=render_html_report(spec,headers,rows,digest,audit=audit)
            response=HttpResponse(content,content_type='text/html; charset=utf-8')
            response['Content-Disposition']='attachment; filename="EnGenie-preview.html"';response['Cache-Control']='private, no-store'
            response['X-Content-Type-Options']='nosniff';return response
        response=HttpResponse(reports.workbook(spec['title'],headers,rows,audit),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition']='attachment; filename="EnGenie-preview.xlsx"';response['Cache-Control']='no-store';return response
    except ValueError as exc:return JsonResponse({'ok':False,'error':str(exc)},status=400)

@require_GET
def public_download(request,token):
    try:
        data=signing.loads(token,salt='feed-report',max_age=7*24*3600)
        delivery=FeedReportDelivery.objects.select_related('plan__feed__kb','plan__tracker__kb','plan__created_by').get(pk=data['id'])
        if not secrets.compare_digest(delivery.token_digest,hashlib.sha256(token.encode()).hexdigest()) or not delivery.expires_at or delivery.expires_at<=timezone.now():raise ValueError()
        source=plan_source(delivery.plan)
        reports.require_feed(delivery.plan.created_by, source)
        if delivery.plan.tracker_id and not scope_accessible(source, delivery.tracker_scope, public_viewer=request.user, download=True):
            raise ValueError()
        if (source.kb.visibility == 'individual' or access.root_kb(source.kb).visibility=='individual') and not access.kb_accessible(request.user,source.kb):raise ValueError()
        if request.GET.get('format')=='html':
            if not delivery.html_content:raise ValueError()
            response=HttpResponse(bytes(delivery.html_content),content_type='text/html; charset=utf-8')
            response['Cache-Control']='private, no-store';response['Referrer-Policy']='no-referrer'
            response['X-Content-Type-Options']='nosniff'
            response['Content-Security-Policy']='sandbox allow-scripts allow-modals allow-popups allow-popups-to-escape-sandbox; frame-ancestors \'none\''
            return response
        response=HttpResponse(bytes(delivery.content),content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition']='attachment; filename="EnGenie-report.xlsx"';response['Cache-Control']='no-store'
        response['Referrer-Policy']='no-referrer';response['X-Content-Type-Options']='nosniff';return response
    except (signing.BadSignature,ValueError,KeyError,TypeError,FeedReportDelivery.DoesNotExist):raise Http404('报告链接已失效。') from None
