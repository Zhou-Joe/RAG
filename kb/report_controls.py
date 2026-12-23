"""Creator-only web controls for report schedules; collection settings are untouched."""
from django.db import transaction
from django.db.models import Case, OuterRef, Subquery, Value, When
from django.urls import reverse
from django.utils import timezone
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from . import access,feed_reports as reports
from .feed_cron import CronSchedule
from .models import ConnectorDraft, ConnectorEvent, FeedReportDelivery, FeedReportPlan
from .report_sources import TrackerReportSource, report_plan


def with_last_result(plans):
    """Only the latest outcome is needed in lists, never an attachment or its contents."""
    last = FeedReportDelivery.objects.filter(plan=OuterRef("pk")).exclude(status="preview").order_by("-created_at", "-pk")
    return plans.annotate(last_result=Subquery(last.values("status")[:1]))


def selection(plan):
    saved=plan.spec.get('delivery')
    if isinstance(saved,dict) and saved.get('kind') in reports.DELIVERY_KINDS:return saved
    if plan.tracker_id:
        return {}
    # Legacy approvals did not persist their channel in the plan. Recover only
    # from an exactly matching approved definition, never from a report title.
    keys=('kind','title','columns','range','filters','group_by','aggregates','schedule','trigger','digest','teams_card')
    for job in ConnectorDraft.objects.filter(feed=plan.feed,user_id=plan.created_by_id,status='enabled',spec__kind='report').order_by('-created_at')[:20]:
        if all(job.spec.get(key)==plan.spec.get(key) for key in keys):
            chosen=reports.delivery_selection(job)
            if chosen:return chosen
    return {}


def state(feed,user):
    plan=report_plan(feed)
    result=reports.summary(feed,selection(plan) if plan and plan.spec.get('kind')=='report' else None)
    result.update(has_report=bool(plan and plan.spec.get('kind')=='report' and plan.spec.get('columns')),
        can_edit=access.can_edit_feed(user,feed),control_url=(reverse('kb:tracker_delivery_action',args=[feed.kb.slug, plan.pk])
            if isinstance(feed, TrackerReportSource) else reverse('kb:report_schedule_control',args=[feed.pk])))
    if plan:result['schedule']={'mode':plan.schedule_mode,'cron':plan.cron,'timezone':plan.timezone}
    if result['can_edit'] and plan and plan.created_by_id == user.pk:
        result['wechat_settings_url'] = reverse('accounts:wechat')
        if 'email' in result['saved_workflow_types']:
            result['saved_recipient'] = result['recipient'] or reports._stored_destination(plan).get('recipient', '')
    return result


def require_ready(plan,chosen,digest=None):
    config=reports.select_destination(reports.destination(plan),chosen)
    if config.get('kind') == 'desktop':return
    if config.get('kind') == 'wechat':
        from .wechat_reports import require_connection
        require_connection(plan.created_by_id)
        return
    reports.selected_workflow(config)
    digest=plan.spec.get('digest',{}) if digest is None else digest
    reports.require_html_attachment_mapping(config,digest)
    address=reports.site_address(config)
    if not address['available'] and digest.get('email_format')!='html_attachment':raise ValueError(address['reason'])
    if config.get('kind')=='email':
        try:validate_email(config.get('recipient',''))
        except (ValidationError,TypeError):raise ValueError('请先在对话中补充报告的收件邮箱。') from None


def delete_plan(plan):
    """Remove a locked plan and its reports; a feed also owns reusable delivery settings."""
    from .connector_sessions import discard
    owner_id = plan.created_by_id if plan.tracker_id else plan.feed.created_by_id
    if plan.tracker_id:
        draft_ids = list(plan.tracker_drafts.values_list('pk', flat=True))
        plan.delete()  # Drafts, runs, desktop notices and their attachments cascade together.
    else:
        feed, destination = plan.feed, plan.destination
        # Feed conversations interleave collection and delivery turns. Keep the
        # parent chain intact and retire just the report previews for this feed.
        drafts = ConnectorDraft.objects.filter(user_id=owner_id, tracker_plan__isnull=True)
        linked = set(drafts.filter(feed=feed).values_list('pk', flat=True))
        parents = linked
        while parents:
            parents = set(drafts.filter(feed__isnull=True, parent_id__in=parents)
                          .values_list('pk', flat=True)) - linked
            linked.update(parents)
        report_turns = drafts.filter(pk__in=linked, spec__kind='report')
        draft_ids = list(report_turns.values_list('pk', flat=True))
        ConnectorEvent.objects.filter(job_id__in=draft_ids).delete()
        # A feed-bound turn must remain a valid entry point for editing its collection.
        status = Case(When(feed__isnull=False, then=Value('enabled')), default=Value('answered'))
        report_turns.update(status=status, spec={}, preview={'answer':'这条投递计划已删除。'},
                            events=[], questions=[], context_snapshot='', metrics={}, sources=[], error='')
        plan.delete()
        if destination:
            FeedReportPlan.objects.create(feed=feed, created_by_id=owner_id, destination=destination)
    if draft_ids:
        transaction.on_commit(lambda: discard(draft_ids, owner_id))


@transaction.atomic
def change(user,feed,data):
    reports.require_feed(user,feed);access.require_feed_builder(user,feed)
    if not isinstance(data,dict):raise ValueError('报告计划格式无效。')
    action=data.get('action')
    if action not in ('pause','resume','update_schedule','update_digest','update_delivery','delete'):raise ValueError('不支持的报告计划操作。')
    plan=report_plan(feed,lock=True)
    if not plan:raise ValueError('请先通过 EnGenie 创建并确认报告。')
    if action == 'update_delivery':
        if (plan.created_by_id != user.pk or plan.spec.get('kind') != 'report' or plan.writes_tracker
                or data.get('plan_revision') != plan.updated_at.isoformat()):
            raise ValueError('投递计划已变更，请刷新后再操作。')
        chosen = {'kind': data.get('kind')}
        if chosen['kind'] not in reports.DELIVERY_KINDS:
            raise ValueError('请选择桌面、邮件、Teams 或微信。')
        config = reports._stored_destination(plan)
        previous = selection(plan)
        if previous.get('kind') == 'email' and previous.get('recipient'):
            config['recipient'] = previous['recipient']
        if chosen['kind'] == 'email':
            recipient = config.get('recipient')
            if recipient:
                chosen['recipient'] = recipient
        require_ready(plan, chosen)
        reports.validate_report_visibility(feed, plan.spec)
        # Preserve the encrypted workflow settings for later use. Never switch
        # a running plan merely because a different channel was previewed.
        config = reports.select_destination(config, chosen)
        plan.destination = reports._pack_destination(config)
        plan.spec = {**plan.spec, 'delivery':chosen}
        plan.save(update_fields=['spec','destination','updated_at'])
        return {'ok':True,'report':state(feed,user),'message':'投递方式已更新。'}
    if action == 'delete':
        if plan.created_by_id not in (None, user.pk) or plan.spec.get('kind') != 'report' or data.get('plan_revision') != plan.updated_at.isoformat():
            raise ValueError('投递计划已变更，请刷新后再操作。')
        delete_plan(plan)
        result = {'ok':True, 'message':'投递计划已删除。'}
        if not isinstance(feed, TrackerReportSource):
            result['report'] = state(feed,user)
        return result
    before=(plan.spec,plan.schedule_mode,plan.cron,plan.timezone,plan.enabled,plan.next_run_at)
    digest_supplied='digest' in data
    digest=None
    if digest_supplied or action=='update_digest':
        if plan.spec.get('kind')!='report' or not plan.spec.get('columns'):raise ValueError('请先通过 EnGenie 创建并确认报告。')
        from .report_digest import normalize_digest
        digest=normalize_digest(data.get('digest'),reports.output_headers(plan.spec))
        reports.require_html_attachment_mapping(reports.select_destination(reports.destination(plan),selection(plan)),digest)
    if action=='pause':
        plan.enabled=False;plan.next_run_at=None
    elif action=='update_digest':
        plan.spec={**plan.spec,'digest':digest}
    else:
        if plan.spec.get('kind')!='report' or not plan.spec.get('columns'):raise ValueError('请先通过 EnGenie 创建并确认报告。')
        chosen=selection(plan)
        old=(plan.schedule_mode,plan.cron,plan.timezone)
        schedule=reports.report_schedule(data.get('schedule') if action=='update_schedule' else
            {'mode':plan.schedule_mode,'cron':plan.cron,'timezone':plan.timezone},feed)
        if schedule['mode']=='after_collection' and plan.schedule_mode!='after_collection':raise ValueError('请选择独立的报告发送频率。')
        if plan.spec.get('trigger') and schedule['mode']=='after_collection':raise ValueError('条件触发报告需使用独立的检查频率或按需检查。')
        if action=='resume' and schedule['mode']=='manual':raise ValueError('当前仅按需发送，请先设置定时频率。')
        enabled=(True if action=='resume' else plan.enabled) and schedule['mode']!='manual'
        if enabled:
            if isinstance(feed, TrackerReportSource):
                reports.validate_report_visibility(feed, plan.spec)
            require_ready(plan,chosen,digest if digest_supplied else None)
        plan.spec={**plan.spec,'schedule':schedule,**({'delivery':chosen} if chosen else {})}
        plan.schedule_mode=schedule['mode'];plan.cron=schedule.get('cron','');plan.timezone=schedule['timezone']
        if not enabled or plan.schedule_mode!='cron':plan.next_run_at=None
        elif not plan.enabled or plan.next_run_at is None or old!=(plan.schedule_mode,plan.cron,plan.timezone):
            plan.next_run_at=CronSchedule(plan.cron,plan.timezone).next_after(timezone.now())
        plan.enabled=enabled
    if digest_supplied and action!='update_digest':
        plan.spec={**plan.spec,'digest':digest}
    after=(plan.spec,plan.schedule_mode,plan.cron,plan.timezone,plan.enabled,plan.next_run_at)
    if before!=after:plan.save(update_fields=['spec','schedule_mode','cron','timezone','enabled','next_run_at','updated_at'])
    messages={'pause':'报告发送已暂停；已提交的发送可能仍会完成。','resume':'报告发送已启用。','update_schedule':'报告发送频率已保存。','update_digest':'EnGenie 摘要设置已保存；发送计划保持不变。'}
    return {'ok':True,'report':state(feed,user),'message':messages[action]}
