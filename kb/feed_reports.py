"""Reviewed report rules over one feed's records; no model-generated executable code."""
from __future__ import annotations

import hashlib
import io
import json
import secrets
import subprocess
import sys
from datetime import timedelta
from html import escape
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from . import access
from .feed_cron import CronSchedule
from .report_conditions import digest_condition
from .models import FeedReportPlan, FeedReportDelivery, KnowledgeFeed, TrackerRow
from .report_sources import (TrackerReportSource, TrackerReportScope, detail_records, latest_tracker_rows,
                             plan_source, report_detail, report_plan, require_tracker_owner, scope_accessible)

MAX_ROWS = 5000
DELIVERY_KINDS = ('desktop', 'email', 'teams', 'wechat')
INBOX_CHANNELS = ('desktop', 'wechat')

def workflow_url(value):
    """Only Microsoft HTTPS workflow invocation endpoints, never interactive share links."""
    if not isinstance(value,str) or len(value)>8000:raise ValueError('请提供有效的工作流 HTTP 触发地址。')
    try:
        parsed=urlsplit(value);host=(parsed.hostname or '').lower();port=parsed.port
    except ValueError:raise ValueError('工作流地址无效。') from None
    if (parsed.scheme!='https' or parsed.username or parsed.password or parsed.fragment or port not in (None,443)
        or not any(host.endswith(suffix) for suffix in ('.environment.api.powerplatform.com','.logic.azure.com','.logic.azure.cn'))
        or '/triggers/' not in parsed.path or not parsed.path.endswith('/invoke') or not parsed.query):
        raise ValueError('请粘贴 Microsoft 工作流的 HTTP 触发地址；RunFromLink/分享链接不能用于定时发送。')
    return value

def public_base(value):
    if not isinstance(value,str) or len(value)>500:raise ValueError('请填写报告站点的公开地址。')
    value=value.strip()
    try:parsed=urlsplit(value);parsed.port
    except ValueError:raise ValueError('报告站点地址无效。') from None
    if any(ord(char)<32 for char in value) or '\\' in value:raise ValueError('报告站点地址无效。')
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError('请填写报告站点的完整公开地址，例如 https://reports.example.com。')
    import ipaddress
    host=parsed.hostname.rstrip('.').lower()
    try:address=ipaddress.ip_address(host);local=address.is_loopback or address.is_unspecified or bool(getattr(address,'ipv4_mapped',None) and (address.ipv4_mapped.is_loopback or address.ipv4_mapped.is_unspecified))
    except ValueError:local=host=='localhost' or host.endswith('.localhost')
    if local:raise ValueError('收件人无法打开本机地址，请使用本站的实际对外地址。')
    return value.rstrip('/')


def site_address(config=None):
    """Resolve the app address for both interactive setup and background delivery."""
    config=config or {}
    saved=config.get('public_base','')
    source=config.get('public_base_source','manual')
    canonical=getattr(settings,'FEED_REPORT_PUBLIC_BASE','')
    if saved and source=='manual':base,source=public_base(saved),'manual'
    elif canonical:base,source=public_base(canonical),'deployment'
    elif saved:base=public_base(saved)
    else:return {'available':False,'public_base':'','source':'','reason':'当前仅有本机地址，无法推断反向代理或端口映射的公开入口。请管理员配置站点公开地址，或从实际对外地址打开本站。'}
    return {'available':True,'public_base':base,'source':source,'reason':''}


def request_site(request):
    """Capture Django's validated external origin, never arbitrary forwarded headers."""
    from django.core.exceptions import DisallowedHost
    if getattr(settings, "FEED_REPORT_PUBLIC_BASE", ""):
        return ""
    try:
        return public_base(request.scheme+'://'+request.get_host()+request.META.get('SCRIPT_NAME','').rstrip('/'))
    except (ValueError, DisallowedHost):
        return ""


def remember_request_site(user,feed,request):
    require_feed(user,feed)
    base = request_site(request)
    if not base or not access.can_edit_feed(user,feed):return
    with transaction.atomic():
        plan=report_plan(feed,lock=True,create_for=user)
        config=_stored_destination(plan)
        if config.get('public_base') and config.get('public_base_source','manual')=='manual':return
        if config.get('public_base')==base and config.get('public_base_source')=='request':return
        config.update(public_base=base,public_base_source='request')
        plan.destination=_pack_destination(config)
        plan.save(update_fields=['destination','updated_at'])


def delivery_context(job):
    feed=source_feed(job,required=False)
    if not feed:return {}
    if job.status == 'enabled' and job.spec.get('kind') == 'report':
        from .report_controls import state
        return state(feed, job.user)
    return summary(feed,delivery_selection(job) if job.spec.get('kind')=='report' else None)


def require_feed(user,feed):
    if isinstance(feed, TrackerReportSource):
        require_tracker_owner(user, feed.plan)
        return
    if not user or not user.is_active or not access.can_use_kbs(user) or not access.can_manage_kb(user,feed.kb):
        raise ValueError('没有此自动任务的管理权限。')

def source_feed(job,*,required=True):
    seen=set();candidate=job
    while candidate and candidate.pk not in seen and len(seen)<100:
        seen.add(candidate.pk)
        if candidate.user_id!=job.user_id:raise ValueError('原任务不属于当前账号。')
        if candidate.tracker_plan_id:
            plan = FeedReportPlan.objects.select_related('tracker__kb', 'created_by').get(pk=candidate.tracker_plan_id)
            require_tracker_owner(job.user, plan)
            return TrackerReportSource(plan)
        if candidate.feed_id:
            feed=KnowledgeFeed.objects.select_related('kb','created_by').get(pk=candidate.feed_id)
            require_feed(job.user,feed);return feed
        candidate=candidate.parent
    if required:raise ValueError('请先启用采集任务，再在同一对话中配置报告。')
    return None

def _stored_destination(plan):
    from .feed_credentials import _cipher
    try:config = json.loads(_cipher().decrypt(plan.destination.encode())) if plan.destination else {}
    except Exception:raise ValueError('报告发送设置无法解密，请重新保存工作流地址。') from None
    for kind in ('email', 'teams'):
        task_url = config.pop(f'task_{kind}_url', '')
        if task_url and config.get(f'{kind}_profile'):
            config.setdefault('workflows', {})[kind] = task_url
            if config.get('kind') == kind:
                config.update(url=task_url, url_kind=kind)
    return config


def _pack_destination(config):
    """Store references separately from inactive task links, including for legacy workers."""
    from .feed_credentials import _cipher
    bindings = workflow_bindings(config)
    packed = dict(config)
    for kind in ('email', 'teams'):
        if not config.get(f'{kind}_profile'):
            continue
        packed[f'task_{kind}_url'] = bindings.pop(kind, '')
        packed['workflows'] = bindings
        if config.get('kind') == kind:
            packed.update(url='', url_kind='')
    return _cipher(create=True).encrypt(json.dumps(packed).encode()).decode()


def destination(plan):
    """Resolve only the plan owner's explicit references, never fall back to a dormant URL."""
    from accounts.teams_workflows import linked_workflow

    config = _stored_destination(plan)
    bindings = workflow_bindings(config)
    for kind in ('email', 'teams'):
        reference = config.get(f'{kind}_profile')
        if not reference:
            continue
        config[f'task_{kind}_workflow_saved'] = bool(bindings.pop(kind, ''))
        owner = plan.created_by_id
        url, support = ('', False)
        if plan.tracker_id or plan.feed.created_by_id == owner:
            url, support = linked_workflow(reference, owner, kind=kind)
        if kind == 'email':
            config['task_html_attachments_supported'] = bool(config.get('html_attachments_supported'))
            config['html_attachments_supported'] = bool(url and support)
        if url:
            bindings[kind] = url
        config['workflows'] = bindings
        if config.get('kind') == kind:
            config.update(url=url, url_kind=kind)
    return config


def workflow_bindings(config):
    """Capability URLs stay encrypted and are bound to an explicit delivery type."""
    bindings={key:value for key,value in config.get('workflows',{}).items() if key in ('email','teams') and isinstance(value,str) and value}
    kind=config.get('kind');url=config.get('url')
    if kind in ('email','teams') and url and config.get('url_kind',kind)==kind:bindings.setdefault(kind,url)
    return bindings


def selected_workflow(config):
    kind=config.get('kind');url=workflow_bindings(config).get(kind)
    if not url and config.get(f'{kind}_profile'):
        raise ValueError(workflow_setup_hint(config, kind))
    if not url:raise ValueError('请先由任务创建者在「自主数据引擎 → 编辑配置」保存'+('Teams频道' if kind=='teams' else '邮件')+'工作流 URL，再返回对话继续。')
    return workflow_url(url)


@transaction.atomic
def configure(user,feed,data):
    require_feed(user,feed);access.require_feed_builder(user,feed)
    plan=report_plan(feed,lock=True,create_for=user)
    old=_stored_destination(plan);kind=data.get('kind',old.get('kind','desktop'))
    if kind not in DELIVERY_KINDS:raise ValueError('请选择桌面、邮件、Teams 或微信。')
    if kind == 'wechat' and any(data.get(k) for k in ('recipient','peer_id','url','public_base')):
        raise ValueError('微信报告仅发送给创建者本人，无需填写收件人或链接。')
    bindings=workflow_bindings(old)
    has_binding = kind in bindings or old.get(f'{kind}_profile')
    supplied=data.get('url') or (old.get('pending_url') if not has_binding else None)
    if supplied and kind not in INBOX_CHANNELS:bindings[kind]=workflow_url(supplied)
    url=bindings.get(kind,'')
    if kind in INBOX_CHANNELS and not data.get('public_base'):
        address = {'public_base':old.get('public_base',''), 'source':old.get('public_base_source','')}
    else:
        address=site_address({'public_base':data['public_base']} if data.get('public_base') else old)
    recipient=data.get('recipient',old.get('recipient','')).strip()
    if kind=='email' and recipient:
        try:validate_email(recipient)
        except ValidationError:raise ValueError('请填写有效的收件人邮箱。') from None
        if any(c in recipient for c in '\r\n'):raise ValueError('收件人地址不能换行。')
    if 'html_attachments_supported' in data and type(data['html_attachments_supported']) is not bool:
        raise ValueError('HTML 附件支持设置必须为布尔值。')
    attachment_support = bool(old.get('html_attachments_supported'))
    if not old.get('email_profile') or (kind == 'email' and supplied):
        if 'html_attachments_supported' in data:
            attachment_support = data['html_attachments_supported']
        elif bindings.get('email') != workflow_bindings(old).get('email'):
            attachment_support = False
    config={'kind':kind,'url':url,'url_kind':kind if url else '', 'workflows':bindings,
        'public_base':address['public_base'],'public_base_source':address['source'],'recipient':recipient,
        'html_attachments_supported':bool(attachment_support)}
    for channel in ('email', 'teams'):
        key = f'{channel}_profile'
        if old.get(key) and not (kind == channel and supplied):
            config[key] = old[key]
    plan.destination=_pack_destination(config)
    if not isinstance(feed, TrackerReportSource):
        plan.enabled=False
    plan.created_by=user;plan.save()
    return plan


@transaction.atomic
def save_workflow_settings(user,feed,data):
    """Update explicit per-feed bindings without touching collection or report rules."""
    access.require_feed_builder(user,feed)
    replacements={}
    for kind in ('email','teams'):
        value=data.get(kind+'_workflow_url','')
        if not isinstance(value,str):raise ValueError('工作流 URL 格式无效。')
        if value.strip():replacements[kind]=workflow_url(value.strip())
    sources = {}
    for kind in ('email', 'teams'):
        source = data.get(f'{kind}_workflow_source', 'task' if kind in replacements else None)
        if source is None:
            continue
        if source != 'task' and kind in replacements:
            raise ValueError('请选择个人信息中的工作流，或填写任务专用链接。')
        sources[kind] = source

    flag_supplied = 'html_attachments_supported' in data
    if flag_supplied and type(data['html_attachments_supported']) is not bool:
        raise ValueError('HTML 附件支持设置必须为布尔值。')
    if not replacements and not flag_supplied and not sources:
        return False
    if (not replacements and not data.get('html_attachments_supported')
            and all(value == 'task' for value in sources.values()) and report_plan(feed) is None):
        return False

    from accounts.teams_workflows import task_reference
    plan = report_plan(feed, lock=True, create_for=user)
    config = _stored_destination(plan)
    bindings = workflow_bindings(config)
    references_changed = False
    for kind, source in sources.items():
        key = f'{kind}_profile'
        previous = config.get(key)
        reference = task_reference(user, source, previous, kind=kind)
        if reference != previous:
            references_changed = True
            if reference:
                config[key] = reference
            else:
                config.pop(key, None)

    changed = {kind for kind, value in replacements.items() if bindings.get(kind) != value}
    # This flag belongs to the task URL. A profile's capability comes from its
    # owner at send time, even if an old client posts a stale checkbox value.
    previous_support = bool(config.get('html_attachments_supported'))
    support = previous_support
    if not config.get('email_profile'):
        if flag_supplied:
            support = data['html_attachments_supported']
        elif 'email' in changed:
            support = False
    if not (changed or references_changed or config.get('pending_url') or support != previous_support):
        return False
    bindings.update(replacements)
    config['workflows'] = bindings
    config['html_attachments_supported'] = support
    config.pop('pending_url', None)
    kind = config.get('kind')
    if kind in changed:
        config.update(url=bindings[kind], url_kind=kind)
    plan.destination = _pack_destination(config)
    plan.save(update_fields=['destination', 'updated_at'])
    return True


def delivery_selection(job, *, plan=None):
    saved=job.spec.get('delivery') or job.preview.get('delivery') or {}
    # The owner may have changed channels in the plan controls since approval.
    if job.status == 'enabled' and plan and plan.created_by_id == job.user_id:
        saved = plan.spec.get('delivery') or saved
    if saved.get('kind') not in DELIVERY_KINDS:return {}
    result={'kind':saved['kind']}
    if saved['kind']=='email' and 'recipient' in saved:result['recipient']=saved['recipient']
    return result


def select_destination(config,selection=None):
    if not selection:
        if config.get('kind') or config.get('pending_url'):
            return config
        bindings = workflow_bindings(config)
        if len(bindings) == 1:
            kind = next(iter(bindings))
            if kind == 'teams' or config.get('recipient'):
                return {**config, 'kind':kind}
        return {**config, 'kind': 'desktop'}
    kind=selection.get('kind',config.get('kind'))
    if kind not in DELIVERY_KINDS:raise ValueError('请选择桌面、邮件、Teams 或微信。')
    if kind == 'wechat' and any(selection.get(k) for k in ('recipient','peer_id','url','public_base')):
        raise ValueError('微信报告仅发送给创建者本人，无需填写收件人或链接。')
    bindings=workflow_bindings(config)
    result={**config,'kind':kind,'workflows':bindings,'url':bindings.get(kind,''),'url_kind':kind}
    if kind=='email' and 'recipient' in selection:
        recipient=selection['recipient']
        if not isinstance(recipient,str):raise ValueError('请填写有效的收件人邮箱。')
        recipient=recipient.strip()
        if recipient:
            try:validate_email(recipient)
            except ValidationError:raise ValueError('请填写有效的收件人邮箱。') from None
            if any(c in recipient for c in '\r\n'):raise ValueError('收件人地址不能换行。')
        result['recipient']=recipient
    return result


def _uses_profile(delivery, kind):
    return bool(delivery.get(f'{kind}_profile') or delivery.get(f'{kind}_workflow_source', 'task') != 'task')


def html_attachment_hint(delivery=None):
    if _uses_profile(delivery or {}, 'email'):
        return '请在 Power Automate 的邮件工作流中映射 attachments 数组的 Name 和 ContentBytes，再到「个人信息 → 投递工作流」确认附件映射。'
    return '请先在现有 Power Automate 邮件工作流中将 attachments 数组的 Name 和 ContentBytes 映射到邮件附件，然后在发送设置勾选支持 HTML 附件。'


def require_html_attachment_mapping(config,digest):
    if config.get('kind') in INBOX_CHANNELS:return
    if digest.get('enabled') and digest.get('email_format')=='html_attachment':
        if config.get('kind')!='email':raise ValueError('HTML 附件仅支持邮件发送；Teams 请使用正文和链接。')
        if not config.get('html_attachments_supported'):raise ValueError(html_attachment_hint(config))


def workflow_setup_hint(delivery,kind=None):
    kind=kind or delivery.get('kind')
    if kind == 'wechat':
        from .wechat_reports import SETUP
        return SETUP
    if kind == 'email' and _uses_profile(delivery, kind):
        if 'html_attachment_mapping' in delivery.get('missing', []) and 'workflow_url' not in delivery['missing']:
            return html_attachment_hint(delivery)
        return '请先在个人信息中保存邮件工作流。'
    if kind == 'teams' and _uses_profile(delivery, kind):
        return '请先在个人信息中保存所选的 Teams 工作流。'
    if delivery.get('source_kind') == 'tracker' and 'html_attachment_mapping' not in delivery.get('missing', []):
        return '请在本页「投递设置」选用个人工作流或保存任务专用链接，再继续配置报告。'
    if 'html_attachment_mapping' in delivery.get('missing',[]):return html_attachment_hint()
    return '请在「自主数据引擎 → 编辑配置 → 报告投递」选用个人工作流或保存任务专用链接，再返回对话继续。'


def summary(feed,selection=None,*,digest=None):
    from .feed_names import current_name
    plan=report_plan(feed)
    data=select_destination(destination(plan) if plan else {},selection)
    try:
        address=site_address(data)
    except ValueError:
        if data.get('kind') not in INBOX_CHANNELS:raise
        address={'available':False,'public_base':'','source':'','reason':''}
    last=(plan.deliveries.exclude(status='preview').only('status','error','digest','tracker_scope')
          .order_by('-created_at').first()) if plan else None
    tracker_source = isinstance(feed, TrackerReportSource)
    last_visible = bool(last and (not tracker_source or scope_accessible(feed, last.tracker_scope)))
    last_decision = (last.digest or {}).get('decision') if last_visible else None
    # A plan title can describe a field that has since been hidden.
    display_spec = visible_report_spec(feed, plan.spec) if plan and plan.spec else {}
    bindings=workflow_bindings(data);selected=bindings.get(data.get('kind'),'')
    missing=[]
    desktop = data.get('kind') in INBOX_CHANNELS
    wechat = data.get('kind') == 'wechat'
    if wechat:
        from .wechat_reports import connected
        if not connected(feed.created_by_id):
            missing.append('wechat_connection')
    if not desktop and not selected and (data.get('kind') or not bindings) and not (not data.get('kind') and data.get('pending_url')):missing.append('workflow_url')
    if not data.get('kind'):missing.append('kind')
    requested_digest=(plan.spec.get('digest',{}) if plan else {}) if digest is None else digest
    html_mode=bool(requested_digest.get('enabled') and requested_digest.get('email_format')=='html_attachment' and data.get('kind')=='email')
    if not desktop and not address['available'] and not html_mode:missing.append('public_base')
    if data.get('kind')=='email' and not data.get('recipient'):missing.append('recipient')
    digest=(plan.spec.get('digest',{}) if plan else {}) if digest is None else digest
    if digest.get('enabled') and digest.get('email_format')=='html_attachment' and data.get('kind')=='email' and not data.get('html_attachments_supported'):
        missing.append('html_attachment_mapping')
    settings_url = feed.settings_url if tracker_source else reverse('kb:feeds')+'?kb='+feed.kb.slug+'&edit='+str(feed.pk)
    if wechat:
        settings_url = reverse('accounts:wechat')
    if _uses_profile(data, data.get('kind')) and ('workflow_url' in missing or 'html_attachment_mapping' in missing):
        settings_url = reverse('accounts:profile') + '#teams-workflows'
    return {'configured':not missing,'has_report':bool(plan and plan.spec.get('kind')=='report' and plan.spec.get('columns')),'enabled':bool(plan and plan.enabled),'workflow_saved':bool(selected),'workflow_type':data.get('kind') if selected else '',
        'source_kind':'tracker' if isinstance(feed, TrackerReportSource) else 'feed',
        'settings_url':settings_url,
        'workflow_setup_hint':'' if desktop and not missing else workflow_setup_hint({**data,'missing':missing,'source_kind':'tracker' if tracker_source else 'feed'}),
        'html_attachments_supported':bool(data.get('html_attachments_supported')),
        'email_workflow_source':(data.get('email_profile') or {}).get('target', 'task'),
        'task_email_workflow_saved':data.get('task_email_workflow_saved', 'email' in bindings),
        'task_html_attachments_supported':bool(data.get('task_html_attachments_supported', data.get('html_attachments_supported'))),
        'teams_workflow_source':(data.get('teams_profile') or {}).get('target', 'task'),
        'task_teams_workflow_saved':data.get('task_teams_workflow_saved', 'teams' in bindings),
        'saved_workflow_types':sorted(bindings),'untyped_workflow_saved':bool(data.get('pending_url')),'missing':missing,'kind':data.get('kind'),
        'recipient':data.get('recipient','') if data.get('kind')=='email' else '','public_base':address['public_base'],'public_base_source':address['source'],
        'site_address_available':address['available'],'site_address_note':address['reason'],
        'title':(display_spec.get('title') or current_name(feed)) if plan else '',
        'schedule':plan.spec.get('schedule',{'mode':plan.schedule_mode,'cron':plan.cron,'timezone':plan.timezone}) if plan else {},
        'trigger':display_spec.get('trigger'), 'digest':display_spec.get('digest',{'enabled':False}),
        'trigger_state':plan.trigger_state if plan and (not tracker_source or (display_spec and last_visible)) else {},
        'plan_revision':plan.updated_at.isoformat() if plan else '', 'last_run_id':str(last.pk) if last else '',
        'next_run_at':plan.next_run_at.isoformat() if plan and plan.next_run_at else None, 'last_status':last.status if last else '',
        'last_error':last.error if last_visible else '', 'last_decision':last_decision}


def report_visible_fields(feed):
    """An explicit business/table field selection also bounds EnGenie input."""
    from .active_fields import field_selection_owner, visible_fields
    kb = feed.kb
    if isinstance(feed, TrackerReportSource):
        return set(visible_fields(kb, feed.tracker))
    owner = field_selection_owner(kb)
    if owner is None or owner.active_fields is None:
        return None
    tracker = getattr(kb, 'tracker', None) or getattr(owner, 'tracker', None)
    return set(visible_fields(kb, tracker))


def project_report_values(values, selected):
    return dict(values) if selected is None else {key: value for key, value in values.items() if key in selected}


def validate_report_calculation(computed, feed, *, selected=None):
    """Check record-root references, preserving nested operations on visible data."""
    from .connector_calculations import validate_computed
    validate_computed(computed)
    selected = report_visible_fields(feed) if selected is None else selected
    if selected is None:
        return computed
    allowed = selected | {'_record', '_source_id', '_collected_at', '_record_time'}

    def path(value, nested):
        if value in ('', '$root', '$records'):
            return
        rooted = value.startswith('$root.')
        if rooted:
            value = value[6:]
        if nested and not rooted:
            return
        root = (value[1:].split('/', 1)[0].replace('~1', '/').replace('~0', '~')
                if value.startswith('/') else value.split('.', 1)[0])
        if root not in allowed:
            raise ValueError('The calculation references an unavailable field. Unhide the required field before using it.')

    def visit(node, nested=False):
        if not isinstance(node, dict) or 'literal' in node:
            return
        if 'field' in node:
            path(node['field'], nested)
            return
        if node.get('op') == 'duration' and 'args' not in node:
            path(node['start'], nested); path(node['end'], nested)
        for index, arg in enumerate(node.get('args', [])):
            visit(arg, nested or node.get('op') in ('map', 'filter') and index == 1)
        if 'aggregate' in node:
            visit(node['aggregate'], True)

    visit(computed)
    return computed


def validate_report_visibility(feed, spec):
    selected = report_visible_fields(feed)
    if 'subtable' in spec:
        _, selected = report_detail(feed, spec)
    if 'documents' in spec:
        from .report_documents import definition
        if not isinstance(feed, TrackerReportSource):
            raise ValueError('请选择知识库文档投递计划。')
        selected = set(definition(spec['documents'])['fields'])
    if selected is None:
        return
    allowed = selected | {'_record', '_source_id', '_collected_at', '_record_time'}
    for column in spec.get('columns', []):
        if 'computed' in column:
            validate_report_calculation(column['computed'], feed, selected=selected)
        elif column.get('field') not in allowed:
            raise ValueError('The report references an unavailable field. Unhide the required field or update the report.')
    references = [spec.get('range', {}).get('field', '_collected_at')]
    references.extend(item.get('field') for item in spec.get('filters', []))
    if any(reference not in allowed for reference in references):
        raise ValueError('The report references an unavailable field. Unhide the required field or update the report.')


def visible_report_spec(feed, spec):
    if not isinstance(spec, dict):
        return {}
    try:
        validate_report_visibility(feed, spec)
    except (ValueError, TypeError, KeyError):
        return {}
    return spec


def engenie_report_context(feed, context):
    """Do not replay old raw examples or script fields into a restricted KB chat."""
    if report_visible_fields(feed) is None:
        return context
    result = {**context, 'conversation': [], 'previous_connector': {}, 'previous_examples': {},
              'previous_report': visible_report_spec(feed, context.get('previous_report', {}))}
    delivery = dict(result.get('report_delivery') or {})
    for key in ('digest', 'trigger', 'trigger_state', 'last_error', 'last_decision'):
        delivery.pop(key, None)
    result['report_delivery'] = delivery
    return result


def available(feed):
    from django.db.models import Count,Min,Max
    qs=feed.tracker_rows.filter(status='done')
    selected = report_visible_fields(feed)
    fields={'_collected_at','_record_time','_source_id','_record'}
    if isinstance(feed, TrackerReportSource):
        fields.update(selected)
        from .tracker_subtables import available_details
        details = available_details(feed.tracker)
        selected -= {f['label'] for f in details}
    else:
        details = []
        from .active_fields import visible_fields
        registered = visible_fields(feed.kb, getattr(feed.kb, 'tracker', None))
        fields.update(set(registered).intersection(feed.report_fields))
    profiles={}
    for values in qs.values_list('values',flat=True).iterator(chunk_size=500):
        values = project_report_values(values, selected)
        fields.update(values)
        for name,value in values.items():
            profile=profiles.setdefault(name,{'types':{},'samples':[]});kind=type(value).__name__
            profile['types'][kind]=profile['types'].get(kind,0)+1
            sample=value if type(value) in (int,float,bool,type(None)) else str(value)[:160]
            if sample not in profile['samples'] and len(profile['samples'])<5:profile['samples'].append(sample)
    stats=qs.aggregate(rows=Count('pk'),first_collected_at=Min('updated_at'),last_collected_at=Max('updated_at'))
    prior = getattr(report_plan(feed),'spec',{})
    previous_report = visible_report_spec(feed, prior)
    delivery = summary(feed)
    if selected is not None and prior and not previous_report:
        delivery = {key: value for key, value in delivery.items() if key not in ('digest', 'trigger', 'trigger_state', 'last_error', 'last_decision')}
    return {**({'subtables': details} if details else {}),
        'fields':sorted(fields),'field_profiles':profiles,'sample':[project_report_values(values, selected) for values in qs.order_by('-updated_at').values_list('values',flat=True)[:5]],
        'dataset':{key:value.isoformat() if hasattr(value,'isoformat') else value for key,value in stats.items()},
        'write_mode':feed.write_mode,'report':delivery,'previous_report':previous_report,
        'history_note':('可按范围使用本追踪表中已完成且当前可见的记录。' if isinstance(feed, TrackerReportSource)
                        else '仅能使用当前仍保存的记录；覆盖更新模式不保留已覆盖的旧版本。' if feed.write_mode=='upsert'
                        else '可按范围处理此任务保存的全部历史快照。')}


def report_schedule(value,feed):
    from .feed_cron import CronSchedule
    if not isinstance(value,dict) or value.get('mode') not in ('cron','manual','after_collection'):
        raise ValueError('请确认报告何时发送：独立的发送时间和频率，或仅按需发送；不要默认沿用采集计划。')
    mode=value['mode'];zone=value.get('timezone') or feed.timezone
    if isinstance(feed, TrackerReportSource) and mode=='after_collection':
        raise ValueError('追踪表投递需要独立的发送或检查时间。')
    if mode=='cron':
        cron=value.get('cron','');schedule=CronSchedule(cron,zone);schedule.next_after(timezone.now())
        return {'mode':'cron','cron':cron.strip(),'timezone':zone}
    try:ZoneInfo(zone)
    except (ValueError,TypeError,KeyError):raise ValueError('报告时区无效。') from None
    return {'mode':mode,'timezone':zone}


def output_headers(spec):
    return (list(spec.get('group_by', [])) + [item['label'] for item in spec.get('aggregates', [])]
            if spec.get('aggregates') else [column['label'] for column in spec.get('columns', [])])


def normalize(spec,feed,*,legacy=False):
    if not isinstance(spec,dict):raise ValueError('报告配置必须是对象。')
    from .report_conditions import conditional_preview_report
    spec = conditional_preview_report(spec, required=False)
    from .feed_names import current_name
    from .report_messages import report_title,normalize_teams_card
    title=report_title(spec.get('title'),current_name(feed))
    columns=spec.get('columns')
    fields = (report_visible_fields(feed) | {'_collected_at', '_record_time', '_source_id', '_record'}
              if isinstance(feed, TrackerReportSource) else set(available(feed)['fields']))
    documents = None
    detail = None
    if 'subtable' in spec:
        detail, labels = report_detail(feed, spec)
        fields = labels | {'_collected_at', '_record_time', '_source_id', '_record'}
    if 'documents' in spec:
        from . import report_documents
        if not isinstance(feed, TrackerReportSource):
            raise ValueError('文档来源只适用于知识库投递。')
        documents = report_documents.definition(spec['documents'])
        fields = set(documents['fields']) | report_documents.META_FIELDS
        spec = {**spec, 'range': report_documents.period(spec.get('range'), source=feed)}
    elif isinstance(feed, TrackerReportSource) and not feed.tracker.enabled:
        raise ValueError('当前追踪表已关闭，请在报告中提供 documents 提取规则。')
    if not isinstance(columns,list) or not 1<=len(columns)<=30:raise ValueError('请选择1至30个报告字段。')
    clean=[];labels=set()
    for column in columns:
        if not isinstance(column,dict):raise ValueError('报告字段格式无效。')
        label=column.get('label','').strip()
        if not label or len(label)>80 or label in labels:raise ValueError('报告列名需有效且不重复。')
        labels.add(label)
        if 'computed' in column:clean.append({'label':label,'computed':validate_report_calculation(column['computed'],feed,selected=fields if documents or detail else None)})
        else:
            field=column.get('field')
            if field not in fields:raise ValueError('报告引用了未知字段：'+str(field))
            clean.append({'label':label,'field':field})
    scope=spec.get('range',{'mode':'latest'} if legacy else None)
    if not isinstance(scope,dict) or scope.get('mode') not in ('latest','today','yesterday','days','dates','this_week','this_month','last_week','last_month','all'):
        raise ValueError('请确认报告数据范围：全部历史、指定日期、最近若干天、上周、上月或最新一次。')
    default_time = detail['date_field'] if detail and detail.get('date_field') in fields else '_collected_at'
    if not legacy and not documents and not scope.get('field') and default_time == '_collected_at':
        from .feed_timestamps import mapped_time
        if isinstance(feed, TrackerReportSource):
            has_time = feed.tracker_rows.filter(mapped_time(report_visible_fields(feed))).exists()
        else:
            selected = report_visible_fields(feed)
            has_time = bool(feed.timestamp_rule) and (selected is None or feed.timestamp_rule['field'] in selected)
        if has_time:
            default_time = '_record_time'
    scope={**scope,'field':scope.get('field') or default_time}
    if scope['field'] not in fields:raise ValueError('报告日期字段不存在。')
    if scope['mode']=='days' and (type(scope.get('days')) is not int or not 1<=scope['days']<=3660):raise ValueError('历史范围需为1至3660天。')
    if 'include_today' in scope and type(scope['include_today']) is not bool:raise ValueError('是否包含今天需为布尔值。')
    if scope['mode']=='dates':
        from datetime import date
        try:
            start=date.fromisoformat(scope['start']);end=date.fromisoformat(scope['end'])
            if start>end:raise ValueError()
        except (KeyError,TypeError,ValueError):raise ValueError('请填写有效的开始、结束日期。') from None
    filters=spec.get('filters',[])
    if not isinstance(filters,list) or len(filters)>20:raise ValueError('筛选条件过多。')
    for condition in filters:
        if not isinstance(condition,dict) or condition.get('field') not in fields or condition.get('op') not in ('eq','contains','gte','lte') or not isinstance(condition.get('value'),(str,int,float)):
            raise ValueError('报告筛选条件无效。')
    group=spec.get('group_by',[]);aggregates=spec.get('aggregates',[])
    if not isinstance(group,list) or len(group)>5 or len(set(group))!=len(group) or any(label not in labels for label in group):raise ValueError('分组需引用不重复的报告列名。')
    if not isinstance(aggregates,list) or len(aggregates)>20:raise ValueError('汇总格式无效。')
    for item in aggregates:
        if not isinstance(item,dict) or item.get('field') not in labels or item.get('op') not in ('count','sum','avg','min','max') or not isinstance(item.get('label'),str) or not 1<=len(item['label'])<=80 or item['label'] in group:
            raise ValueError('汇总需包含有效的字段、运算和唯一名称。')
    if len({a['label'] for a in aggregates})!=len(aggregates) or group and not aggregates:raise ValueError('分组需设置汇总计算，汇总列名不能重复。')
    schedule=report_schedule(spec.get('schedule',{'mode':'after_collection'} if legacy else None),feed)
    result={'kind':'report','title':title,'columns':clean,'range':scope,'filters':filters,'group_by':group,'aggregates':aggregates,'schedule':schedule}
    if documents:
        result['documents'] = documents
    if detail:
        result['subtable'] = detail['label']
    if 'teams_card' in spec:
        result['teams_card']=normalize_teams_card(spec['teams_card'],output_headers(result))
    if 'digest' in spec:
        from .report_digest import normalize_digest
        result['digest']=normalize_digest(spec['digest'],output_headers(result))
    if 'trigger' in spec:
        from .report_conditions import normalize_trigger
        if schedule['mode']=='after_collection':raise ValueError('条件触发报告需使用独立的检查频率或按需检查。')
        headers=group+[item['label'] for item in aggregates] if aggregates else [column['label'] for column in clean]
        result['trigger']=normalize_trigger(spec['trigger'],headers)
        if digest_condition(result['trigger']) and 'digest' not in result:
            from .report_digest import normalize_digest
            result['digest'] = normalize_digest({'enabled': True}, headers)
    if spec.get('delivery'):
        delivery=select_destination({},spec['delivery']);result['delivery']={'kind':delivery['kind']}
        if delivery['kind']=='email' and 'recipient' in delivery:result['delivery']['recipient']=delivery['recipient']
    if result.get('digest',{}).get('email_format')=='html_attachment':
        kind=result.get('delivery',{}).get('kind')
        if kind is None:
            plan=report_plan(feed)
            kind=destination(plan).get('kind') if plan else None
        if kind=='teams':raise ValueError('HTML 附件仅支持邮件发送；Teams 请使用正文和链接。')
    return result


def date_window(scope,at,zone):
    from datetime import date
    today=timezone.localtime(at,zone).date();mode=scope['mode']
    if mode in ('all','latest'):return None
    if mode=='dates':return date.fromisoformat(scope['start']),date.fromisoformat(scope['end'])
    if mode=='yesterday':return today-timedelta(days=1),today-timedelta(days=1)
    if mode=='this_week':return today-timedelta(days=today.weekday()),today
    if mode=='this_month':return today.replace(day=1),today
    if mode=='last_week':
        end=today-timedelta(days=today.weekday()+1);return end-timedelta(days=6),end
    if mode=='last_month':
        end=today.replace(day=1)-timedelta(days=1);return end.replace(day=1),end
    end=today if scope.get('include_today',True) else today-timedelta(days=1)
    return end-timedelta(days=scope.get('days',1)-1),end


def _tracker_report_records(feed, scope, zone, window, run, *, subtable=None):
    from datetime import datetime, time
    selected = report_visible_fields(feed)
    qs=feed.tracker_rows.filter(status='done').select_related('document','item').order_by('updated_at','pk')
    if scope['mode']=='latest' and isinstance(feed, TrackerReportSource):
        qs=latest_tracker_rows(qs)
    elif scope['mode']=='latest' and feed.write_mode=='append':
        latest=run or feed.runs.filter(status='completed').order_by('-finished_at','-started_at').first()
        if latest:qs=qs.filter(feed_run=latest)
        else:qs=qs.none()
    if window and scope['field'] in ('_collected_at', '_record_time'):
        from .feed_timestamps import mapped_time, time_range
        start, end = window
        first, last = datetime.combine(start, time.min, zone), datetime.combine(end + timedelta(days=1), time.min, zone)
        qs = (qs.filter(time_range(mapped_time(selected), first=first, last=last)) if scope['field'] == '_record_time'
              else qs.filter(updated_at__gte=first, updated_at__lt=last))
    inputs = (detail_records(feed, qs, subtable) if subtable else
              ((r, project_report_values(r.values, selected)) for r in qs.iterator(chunk_size=500)))
    for row, values in inputs:
        record_name = row.record_name if selected is None else next((str(value) for value in values.values() if value not in (None, '', [], {})), 'Record ' + str(row.pk))
        if isinstance(feed, TrackerReportSource) and (row.item_id or row.document_id):
            record_name = row.record_name
        record={**values,'_record':record_name,'_source_id':row.external_id or (str(row.pk) if isinstance(feed, TrackerReportSource) else ''),'_collected_at':timezone.localtime(row.updated_at,zone).isoformat()}
        uses_mapping = row.event_time_text is not None and (selected is None or row.event_time_rule.get('field') in selected)
        record['_record_time'] = row.event_time_text if uses_mapping else record['_collected_at']
        yield record, row


def table(feed,spec,*,run=None,as_of=None,allow_empty=False,diagnostics=None,tracker_scope=None,on_progress=None):
    import math
    from datetime import datetime,date
    from .connector_calculations import evaluate_computed,calculation_inputs,_number
    validate_report_visibility(feed, spec)
    scope=spec['range'];zone=ZoneInfo(spec.get('schedule',{}).get('timezone') or feed.timezone)
    window=date_window(scope,as_of or timezone.now(),zone)
    if 'documents' in spec:
        from .report_documents import records
        inputs = ((record, None) for record in records(feed, spec, as_of, zone, tracker_scope, on_progress))
    else:
        inputs = _tracker_report_records(feed, scope, zone, window, run, subtable=spec.get('subtable'))
    units = {}
    unit_fields = []
    if 'subtable' in spec and any(item['op'] != 'count' for item in spec['aggregates']):
        from .digest_details import unit_columns
        unit_fields = unit_columns(report_detail(feed, spec)[0])
    result=[];buckets={};matched=0
    for record, row in inputs:
        if window and scope['field'] not in ('_collected_at', '_record_time'):
            value=record.get(scope['field'])
            if value in (None,''):continue
            try:
                text=str(value);stamp=datetime.fromisoformat(text.replace('Z','+00:00')) if len(text)>10 else None
                day=(stamp.astimezone(zone) if stamp and stamp.tzinfo else stamp).date() if stamp else date.fromisoformat(text)
            except (TypeError,ValueError):raise ValueError('日期字段含非ISO日期，请选择有效的日期字段，或使用采集日期。') from None
            if not window[0]<=day<=window[1]:continue
        passed=True
        for condition in spec['filters']:
            left=str(record.get(condition['field'],''));right=str(condition['value']);op=condition['op']
            if op in ('gte','lte') and isinstance(condition['value'],(int,float)):
                try:passed=passed and (float(left)>=float(right) if op=='gte' else float(left)<=float(right))
                except ValueError:passed=False
            else:passed=passed and {'eq':lambda:left==right,'contains':lambda:right.casefold() in left.casefold(),'gte':lambda:left>=right,'lte':lambda:left<=right}[op]()
        if not passed:continue
        output={column['label']:evaluate_computed(record,column['computed']) if 'computed' in column else record.get(column['field'],'') for column in spec['columns']}
        if diagnostics is not None:
            for column in spec['columns']:
                if 'computed' not in column:continue
                state=diagnostics.setdefault(column['label'],{'converted':0,'missing':0,'examples':[]})
                value=output[column['label']];state['missing' if value is None else 'converted']+=1
                if len(state['examples'])<5:state['examples'].append({'input':calculation_inputs(record,column['computed']),'output':value})
        matched+=1
        if tracker_scope is not None and row is not None:
            tracker_scope.record(row)
        if spec['aggregates']:
            keys=tuple(str(output.get(key,'')) for key in spec['group_by'])
            if unit_fields:
                unit = tuple(record.get(field) for field in unit_fields)
                if units.setdefault(keys, unit) != unit:
                    raise ValueError('明细包含不同单位，请按单位筛选或分组后统计。')
            if keys not in buckets:
                if len(buckets)>=MAX_ROWS:raise ValueError('报告分组过多，请减少分组字段或日期范围。')
                buckets[keys]=[{'count':0,'sum':0,'min':None,'max':None} for _ in spec['aggregates']]
            for aggregate,state in zip(spec['aggregates'],buckets[keys]):
                value=output.get(aggregate['field'])
                if value in ('',None):continue
                state['count']+=1
                if aggregate['op']=='count':continue
                try:number=_number(value)
                except (TypeError,ValueError):raise ValueError('汇总列「'+aggregate['field']+'」包含无法直接转换的值「'+str(value)[:80]+'」。请用parse_number正则/分隔符/换算规则处理，并用preview_report_calculation验证真实样例；不能直接丢弃数字字符串。') from None
                if not math.isfinite(number):raise ValueError('汇总字段包含无效数值。')
                state['sum']+=number;state['min']=number if state['min'] is None else min(state['min'],number);state['max']=number if state['max'] is None else max(state['max'],number)
        else:
            if len(result)>=MAX_ROWS:raise ValueError('原始明细报告超过5000条，请缩小范围，或改用汇总报告处理全部历史。')
            result.append(output)
    if not matched and not allow_empty:raise ValueError('所选范围没有可报告的数据。')
    if spec['aggregates']:
        for keys,states in buckets.items():
            output=dict(zip(spec['group_by'],keys))
            for aggregate,state in zip(spec['aggregates'],states):
                op=aggregate['op'];count=state['count']
                output[aggregate['label']]=state['sum']/count if op=='avg' and count else state[op] if op=='count' or count else ''
            result.append(output)
    headers=spec['group_by']+[a['label'] for a in spec['aggregates']] if spec['aggregates'] else [c['label'] for c in spec['columns']]
    return headers,result


def workbook(title,headers,rows,audit=None,digest=None):
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill,Alignment
    from openpyxl.utils import get_column_letter
    if sum(len(str(value)) for row in rows for value in row.values())>2_000_000:raise ValueError('报告文本超过大小限制，请减少字段或日期范围。')
    book=Workbook();sheet=book.active;sheet.title='Report';sheet.append(headers)
    for row in rows:
        sheet.append([row.get(header,'') if not isinstance(row.get(header,''),(dict,list)) else json.dumps(row[header],ensure_ascii=False) for header in headers])
    if audit:
        quality=book.create_sheet('Transformations');quality.append(['Field','Valid','Missing / unparsed','Original input sample','Converted sample'])
        for name,state in audit.items():
            for sample in state['examples'] or [{'input':{},'output':None}]:
                value=sample['output'];value=json.dumps(value,ensure_ascii=False) if isinstance(value,(list,dict)) else value
                quality.append([name,state['converted'],state['missing'],json.dumps(sample['input'],ensure_ascii=False)[:2000],value])
        quality.freeze_panes='A2'
        for row in quality:
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
        for column in ('A','D','E'):quality.column_dimensions[column].width=35
    if digest:
        from .report_digest import fact_lines
        digest_sheet=book.create_sheet('EnGenie Digest')
        digest_sheet.append(['EnGenie Digest',digest.get('generated_at','')])
        digest_sheet.append([digest.get('text','')])
        for line in fact_lines(digest.get('facts',{}),digest.get('language','en')):
            digest_sheet.append([line])
        for row in digest_sheet:
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
                cell.alignment=Alignment(vertical='top',wrap_text=True)
        digest_sheet.column_dimensions['A'].width=100
        digest_sheet.freeze_panes='A2'
        facts=digest.get('facts',{})
        aggregates=book.create_sheet('Digest Aggregates')
        aggregates.append(['Scope','Group','Metric','Field','Value','Missing','Non-numeric'])
        def add_digest_facts(scope,item,keys=None):
            group=json.dumps(keys,ensure_ascii=False,default=str) if keys else ''
            aggregates.append([scope,group,'row_count','',item.get('row_count'),None,None])
            for metric in item.get('metrics',[]):
                quality=metric.get('quality',{})
                aggregates.append([scope,group,metric['label'],metric.get('field',''),metric.get('value'),quality.get('missing'),quality.get('non_numeric')])
            for field,stats in item.get('numeric_fields',{}).items():
                for name in ('count','sum','avg','min','max'):
                    aggregates.append([scope,group,name,field,stats.get(name),stats.get('missing'),stats.get('non_numeric')])
        add_digest_facts('final_report_output',facts)
        for group in facts.get('groups',[]):add_digest_facts('group',group,group.get('keys'))
        aggregates.append(['context','','omitted_groups','',facts.get('omitted_groups',0),None,None])
        aggregates.append(['context','','omitted_row_count','',facts.get('omitted_row_count',0),None,None])
        for row in aggregates:
            for cell in row:
                if isinstance(cell.value,str):cell.data_type='s'
                cell.alignment=Alignment(vertical='top',wrap_text=True)
        aggregates.freeze_panes='A2'
        for column in ('A','B','C','D','E'):aggregates.column_dimensions[column].width=35
    for row in sheet:
        for cell in row:
            if isinstance(cell.value,str):cell.data_type='s' # Treat untrusted source text as text, never a formula.
            cell.alignment=Alignment(vertical='top',wrap_text=True)
    for cell in sheet[1]:cell.fill=PatternFill('solid',fgColor='0052D9');cell.font=Font(color='FFFFFF',bold=True)
    sheet.freeze_panes='A2';sheet.auto_filter.ref=sheet.dimensions
    for i,header in enumerate(headers,1):sheet.column_dimensions[get_column_letter(i)].width=min(45,max(16,len(header)*2+4))
    sheet.row_dimensions[1].height=28;book.properties.title=title
    stream=io.BytesIO();book.save(stream);return stream.getvalue()

def preview_time(spec):
    return timezone.now()


def report_fingerprint(headers,rows):
    value=json.dumps({'headers':headers,'rows':rows},ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str,allow_nan=False)
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def report_evaluation(spec, headers, rows, at, audit, user_id):
    """同一次检查中的模型判断和可选摘要共用一次 Digest 结果。"""
    trigger = spec.get('trigger')
    if not trigger:
        return None, None
    if not digest_condition(trigger):
        from .report_conditions import evaluate_trigger
        return evaluate_trigger(trigger, rows), None
    from .personal_services import load_routes, use_routes
    from .report_digest import generate_digest
    with use_routes(load_routes(user_id)):
        digest = generate_digest(spec, headers, rows, as_of=at, audit=audit)
    decision = digest.get('decision', {}) if isinstance(digest, dict) else {}
    if type(decision.get('send')) is not bool or not isinstance(decision.get('reason'), str) or not decision['reason'].strip():
        raise ValueError('EnGenie Digest 未返回有效的发送判断，本次未发送。')
    return {'matched': decision['send'], 'row_count': len(rows), 'matched_rows': None,
            'reason': 'condition_met' if decision['send'] else 'condition_not_met', 'explanation': decision['reason']}, digest


def preview(job,spec):
    feed=source_feed(job)
    supplied_digest = spec.get('digest') if isinstance(spec, dict) else None
    spec = normalize(spec, feed)
    language_chosen = isinstance(supplied_digest, dict) and supplied_digest.get('language')
    if digest_condition(spec.get('trigger')) and spec['digest'].get('enabled') and not language_chosen:
        spec['digest']['language'] = job.response_language
    at=preview_time(spec);audit={}
    scope = TrackerReportScope(feed) if isinstance(feed, TrackerReportSource) else None
    headers,rows=table(feed,spec,as_of=at,allow_empty=True,diagnostics=audit,tracker_scope=scope)
    delivery=summary(feed,spec.get('delivery'),digest=spec.get('digest',{'enabled':False}))
    if delivery.get('kind'):
        spec['delivery']={'kind':delivery['kind']}
        if delivery['kind']=='email':spec['delivery']['recipient']=delivery['recipient']
    trigger=spec.get('trigger')
    evaluation, judged_digest = report_evaluation(spec, headers, rows, at, audit, job.user_id)
    digest_preview={}
    if spec.get('digest',{}).get('enabled'):
        from .report_digest import generate_digest,build_facts
        if judged_digest is not None:
            digest_preview = judged_digest
            if not evaluation['matched']:
                digest_preview = {**digest_preview, 'status': 'skipped', 'reason': 'condition_not_met'}
        elif not rows or evaluation is not None and not evaluation['matched']:
            digest_preview={'enabled':True,'status':'skipped','reason':'no_data' if not rows else 'condition_not_met',
                            'facts':build_facts(headers,rows,spec['digest'])}
        else:
            digest_preview=generate_digest(spec,headers,rows,as_of=at,audit=audit)
        if spec['digest'].get('include_source_links'):
            from .report_presentation import extract_source_links
            digest_preview['source_links']=extract_source_links(headers,rows)
        digest_preview['report_fingerprint']=report_fingerprint(headers,rows)
        if digest_preview.get('text') and spec['digest'].get('email_format') in ('html_attachment','html_link'):
            digest_preview['html']={'filename':'EnGenie-report.html','download_url':reverse('kb:report_preview_download',args=[job.pk])+'?format=html'}
    from .report_messages import teams_card_summary
    from .feed_names import current_name
    card_preview=teams_card_summary(spec,headers,rows) if delivery.get('kind')=='teams' else None
    if card_preview is not None:card_preview['will_send']=evaluation['matched'] if evaluation is not None else bool(rows)
    delivery['title']=spec['title']
    next_at=CronSchedule(spec['schedule']['cron'],spec['schedule']['timezone']).next_after(at).isoformat() if spec['schedule']['mode']=='cron' else None
    return spec,{**({'tracker_scope':scope.snapshot(spec)} if scope else {}),'valid':True,'report':True,'items':len(rows),'headers':headers,'preview':rows[:10],
        'delivery':delivery,'teams_card_preview':card_preview,'transformation_audit':audit,'source_feed':current_name(feed),'preview_as_of':at.isoformat(),'preview_timezone':spec['schedule']['timezone'],
        'trigger':trigger,'trigger_evaluation':evaluation,'next_check_at':next_at if trigger else None,
        'digest':spec.get('digest',{'enabled':False}),'digest_preview':digest_preview,
        'next_send_at':None if trigger else next_at,'warning':'目标日期范围目前暂无数据；可确认规则，发送时将重新读取已保存的数据。' if not rows else '预览使用当前已有数据；发送时会重新计算选定日期范围。','schedule':spec['schedule'],'range':spec['range'],'processing':'aggregate' if spec['aggregates'] else 'raw','note':'报告使用已保存的数据，按自己的发送计划运行；不触发或修改采集任务。'}

def save_report_plan(plan, user, spec, *, enable=True):
    """Install a normalized report under the caller's plan lock."""
    schedule = spec['schedule']
    plan.spec = spec
    plan.document_based = 'documents' in spec
    plan.schedule_mode = schedule['mode']
    plan.cron = schedule.get('cron', '')
    plan.timezone = schedule['timezone']
    plan.enabled = enable and plan.schedule_mode != 'manual'
    plan.next_run_at = (CronSchedule(plan.cron, plan.timezone).next_after(timezone.now())
                        if plan.enabled and plan.schedule_mode == 'cron' else None)
    plan.created_by = user
    plan.save()


def approve(job,user):
    from .models import ConnectorDraft
    from .connector_storage import retain_chain
    with transaction.atomic():
        current=ConnectorDraft.objects.select_for_update().get(pk=job.pk,user=user)
        if current.status=='enabled':return source_feed(current)
        if current.status!='ready' or current.spec.get('kind')!='report':raise ValueError('请先生成报告预览。')
        feed=source_feed(current);access.require_feed_builder(user,feed);plan=report_plan(feed,lock=True,create_for=user)
        if current.tracker_plan_id and not scope_accessible(feed, current.preview.get('tracker_scope')):
            raise ValueError('追踪表可见数据已变更，请重新生成报告。')
        if current.tracker_plan_id and plan.tracker_drafts.filter(created_at__gt=current.created_at).exists():
            raise ValueError('请在最新一轮对话中确认计划。')
        selection=delivery_selection(current)
        config=select_destination(destination(plan),selection)
        if config.get('kind') == 'wechat':
            from .wechat_reports import require_connection
            require_connection(user.pk)
        elif config.get('kind') != 'desktop':
            selected_workflow(config)
            address=site_address(config)
            if not address['available'] and current.spec.get('digest',{}).get('email_format')!='html_attachment':raise ValueError(address['reason'])
        missing=summary(feed,selection,digest=current.spec.get('digest',{'enabled':False}))['missing']
        if 'html_attachment_mapping' in missing:raise ValueError(html_attachment_hint(config))
        if 'wechat_connection' in missing:raise ValueError(workflow_setup_hint(config))
        if missing:raise ValueError('请先补充发送设置：'+'、'.join({'workflow_url':'工作流链接','kind':'投递方式','public_base':'本站公开地址','recipient':'收件邮箱'}[key] for key in missing))
        spec=normalize(current.spec,feed)
        plan.trigger_state={}
        if selection:spec['delivery']=selection
        save_report_plan(plan,user,spec)
        if not current.tracker_plan_id:
            current.feed=feed
        current.status='enabled';current.save(update_fields=['feed','status','updated_at']);retain_chain(current)
    return feed

def download_link(delivery,base):
    token=signing.dumps({'id':str(delivery.pk),'nonce':secrets.token_hex(16)},salt='feed-report')
    delivery.token_digest=hashlib.sha256(token.encode()).hexdigest()
    if not FeedReportDelivery.objects.filter(pk=delivery.pk).update(token_digest=delivery.token_digest):
        raise ValueError('投递计划已变更，请刷新后再操作。')
    path=reverse('kb:report_public_download',args=[token]);parsed=urlsplit(base);prefix=parsed.path.rstrip('/')
    if prefix and path.startswith(prefix+'/'):return parsed.scheme+'://'+parsed.netloc+path
    return base.rstrip('/')+path

def payload(config,spec,headers,rows,url,audit=None,digest=None,*,html_url='',html_content=None):
    title=spec['title'];count=len(rows)
    alert='Condition matched / 触发条件已满足' if spec.get('trigger') else ''
    quality='；'.join(name+'：'+str(state['converted'])+'条有效，'+str(state['missing'])+'条缺失/未解析，原始数据保留' for name,state in (audit or {}).items())
    digest_lines=[]
    if digest:
        from .report_digest import fact_lines
        digest_lines=fact_lines(digest.get('facts',{}),spec.get('digest',{}).get('language','en'))
    if config['kind']=='email':
        from .report_email import email_signature
        signature=email_signature(site_address(config)['public_base'])
        if digest and spec.get('digest',{}).get('email_format')=='html_attachment':
            require_html_attachment_mapping(config,spec['digest'])
            from .report_presentation import render_html_report,email_html_attachment
            html=html_content or render_html_report(spec,headers,rows,digest,report_url=None,source_links=digest.get('source_links'),audit=audit)
            short_body='<h2>'+escape(title)+'</h2><p>EnGenie Digest report is attached as HTML. / EnGenie 摘要报告已作为 HTML 附件提供。</p><p>Open the attachment in a browser for tables and charts. / 请使用浏览器打开附件查看表格和图表。</p>'
            return {'t':config['recipient'],'s':title,'b':short_body+signature,
                    'attachments':[email_html_attachment('EnGenie-report.html',html)]}
        body='<h2>'+escape(title)+'</h2><p>EnGenie report · '+str(count)+' records</p>'+('<p>'+alert+'</p>' if alert else '')+'<table border="1" cellpadding="6"><tr>'+''.join('<th>'+escape(h)+'</th>' for h in headers)+'</tr>'
        for row in rows[:10]:body+='<tr>'+''.join('<td>'+escape(str(row.get(h,''))[:1000])+'</td>' for h in headers)+'</tr>'
        body+='</table>'
        if quality:body+='<p>'+escape(quality)+'</p>'
        if digest:
            body+='<h3>EnGenie Digest</h3><p>'+escape(digest.get('text','')).replace('\n','<br>')+'</p>'
            body+='<p>'+'<br>'.join(escape(line) for line in digest_lines)+'</p>'
            if spec.get('digest',{}).get('include_source_links'):
                from .report_presentation import extract_source_links,source_links_html
                body+=source_links_html(digest.get('source_links') or extract_source_links(headers,rows),language=spec['digest'].get('language','en'))
            if html_url:body+='<p><a href="'+escape(html_url,quote=True)+'">Open interactive HTML report / 打开交互式 HTML 报告</a></p>'
        body+='<p><a href="'+escape(url,quote=True)+'">Download complete Excel report / 下载 Excel 报告</a></p><p>Link expires in 7 days. / 链接7天有效。</p>'
        result={'t':config['recipient'],'s':title,'b':body+signature}
        return result
    card={'type':'AdaptiveCard','$schema':'http://adaptivecards.io/schemas/adaptive-card.json','version':'1.4',
        'body':[{'type':'TextBlock','text':title,'weight':'Bolder','size':'Large','wrap':True}],
        'actions':[{'type':'Action.OpenUrl','title':'Download Excel / 下载报告','url':url}]}
    if html_url:card['actions'].insert(0,{'type':'Action.OpenUrl','title':'Open HTML report / 打开 HTML 报告','url':html_url})
    if any(state.get('missing') for state in (audit or {}).values()):
        card['body'].append({'type':'TextBlock','wrap':True,'text':
            'Some values are unavailable. The complete processing audit is in the Excel report. / 部分数值缺失，完整处理记录请查看 Excel 报告。'})
    if alert:card['body'].append({'type':'TextBlock','text':alert,'wrap':True})
    if digest and spec.get('digest',{}).get('include_source_links'):
        from .report_presentation import extract_source_links,teams_source_actions
        selection=digest.get('source_links') or extract_source_links(headers,rows)
        source_actions=teams_source_actions(selection,limit=3 if html_url else 4)
        card['actions'].extend(source_actions)
        if selection.get('total_links',0)>len(source_actions):
            card['body'].append({'type':'TextBlock','text':f"Source links shown: {len(source_actions)} / {selection['total_links']}. Additional URLs remain in the complete report. / 其余来源链接保留在完整报告中。",'wrap':True})
    from .report_messages import teams_card_summary
    compact=teams_card_summary(spec,headers,rows)
    if compact['facts']:card['body'].append({'type':'FactSet','facts':compact['facts']})
    if compact['omitted_rows']:
        card['body'].append({'type':'TextBlock','wrap':True,'text':
            f"Items shown: {compact['shown_rows']} / {compact['row_count']}. Card space is limited; the complete list is in the Excel report. / 卡片空间有限，完整清单请查看 Excel 报告。"})
    if digest:
        card['body'].append({'type':'TextBlock','text':'EnGenie Digest','weight':'Bolder','wrap':True})
        card['body'].append({'type':'TextBlock','text':digest.get('text',''),'wrap':True})
    return {'type':'message','attachments':[{'contentType':'application/vnd.microsoft.card.adaptive','contentUrl':None,'content':card}]}

def post_workflow(config,body):
    from fos_rag.isolated_model import child_environment
    workflow_url(config['url'])
    result=subprocess.run([sys.executable,'-X','utf8','-m','kb.workflow_worker'],
        input=json.dumps({'url':config['url'],'body':body},ensure_ascii=False),text=True,encoding='utf-8',
        stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=child_environment(),cwd=settings.BASE_DIR,timeout=40,check=False)
    try:reply=json.loads(result.stdout or '{}')
    except ValueError:reply={}
    if result.returncode or not reply.get('ok'):raise ValueError('工作流未确认接收（'+str(reply.get('status','连接超时或失败'))+'）；为避免重复发送，不会自动重试。')
    return reply['status']

def send(plan,*,run=None,spec=None,request_key=None,delivery=None,as_of=None,selection=None):
    scheduled=delivery is not None
    with transaction.atomic():
        # A queued run or test request can outlive the plan selected by the caller.
        current = FeedReportPlan.objects.select_for_update().filter(pk=plan.pk).only(
            "pk", "updated_at", "enabled", "schedule_mode").first()
        if current is None:
            return None
        if scheduled and delivery.scheduled_for:
            if delivery.plan_id != plan.pk or not current.enabled or current.schedule_mode != 'cron' or (
                    current.updated_at != (delivery.plan_revision or plan.updated_at)):
                FeedReportDelivery.objects.filter(pk=delivery.pk, plan=plan, status='pending').update(
                    status='failed', error='报告配置已变更或停用，本次发送已取消。')
                return FeedReportDelivery.objects.filter(pk=delivery.pk, plan=plan).first()
            # Recheck under the plan lock: another scheduler may be dispatching
            # an earlier occurrence or may already have claimed this one.
            scheduled_runs = current.deliveries.filter(scheduled_for__isnull=False)
            if (scheduled_runs.filter(status__in=['preparing', 'sending']).exists()
                    or scheduled_runs.filter(status='pending').order_by('scheduled_for', 'pk')
                    .values_list('pk', flat=True).first() != delivery.pk):
                return None
        source=plan_source(plan)
        try:require_feed(plan.created_by,source)
        except ValueError as exc:
            if delivery is None:raise
            FeedReportDelivery.objects.filter(pk=delivery.pk, status='pending').update(status='failed', error=str(exc))
            return FeedReportDelivery.objects.filter(pk=delivery.pk).first()
        if run is not None and (not plan.enabled or run.status!='completed' or run.feed_id!=plan.feed_id):return None
        if delivery is None:
            key=request_key or ('run:'+str(run.pk) if run else 'test:'+secrets.token_hex(16))
            delivery,created=FeedReportDelivery.objects.get_or_create(plan=plan,request_key=key,defaults={'run':run})
            if not created:return delivery
        if not FeedReportDelivery.objects.filter(pk=delivery.pk,status='pending').update(status='preparing',processing_started_at=timezone.now()):
            return FeedReportDelivery.objects.filter(pk=delivery.pk).first()
    entry = FeedReportDelivery.objects.filter(pk=delivery.pk)
    delivery.status='preparing';trigger=None;desktop_delivered=False
    try:
        # Document extraction can span many model calls. Keep an active send
        # distinguishable from a dead scheduler while it processes the window.
        last_progress = timezone.now()
        def heartbeat():
            nonlocal last_progress
            now = timezone.now()
            if now - last_progress < timedelta(seconds=60):
                return
            active = FeedReportDelivery.objects.filter(pk=delivery.pk, status='preparing')
            if scheduled:
                active = active.filter(plan__enabled=True, plan__updated_at=plan.updated_at)
            if not active.update(processing_started_at=now):
                raise ValueError('投递计划已变更或停止。')
            current = FeedReportPlan.objects.select_related('tracker__kb', 'created_by').get(pk=plan.pk)
            require_feed(current.created_by, plan_source(current))
            last_progress = now
        if plan.writes_tracker:
            from .digest_libraries import materialize
            return materialize(plan, delivery, as_of or timezone.now(), heartbeat)
        spec=normalize(spec or plan.spec,source,legacy=plan.schedule_mode=='after_collection')
        if as_of is None and run is None and not scheduled:as_of=preview_time(spec)
        trigger=spec.get('trigger')
        scope = TrackerReportScope(source) if plan.tracker_id else None
        audit={}
        headers,rows=table(source,spec,run=run,as_of=as_of,allow_empty=bool(trigger) or 'documents' in spec,
                           diagnostics=audit,tracker_scope=scope,on_progress=heartbeat)
        if scope:
            delivery.tracker_scope = scope.snapshot(spec)
        if 'documents' in spec and not rows and not trigger:
            delivery.status = 'skipped'
            delivery.error = '本期没有符合条件的文档记录。'
            saved = entry.filter(status='preparing').update(
                status=delivery.status,error=delivery.error,tracker_scope=delivery.tracker_scope)
            return delivery if saved else entry.first()
        evaluation, judged_digest = report_evaluation(spec, headers, rows, as_of, audit, plan.created_by_id)
        if trigger:
            from .report_conditions import claim_trigger
            if judged_digest is not None:
                delivery.digest = judged_digest
            reason=claim_trigger(plan,delivery,trigger,evaluation,as_of or timezone.now()) if scheduled else '' if evaluation['matched'] else 'condition_not_met'
            if reason:
                delivery.status='skipped';delivery.error=reason
                saved = entry.filter(status='preparing').update(
                    status=delivery.status,error=reason,digest=delivery.digest,tracker_scope=delivery.tracker_scope)
                return delivery if saved else entry.first()
        digest={}
        if spec.get('digest',{}).get('enabled'):
            from .report_digest import generate_digest
            from .personal_services import load_routes, use_routes
            if judged_digest is not None:
                digest = judged_digest
            else:
                with use_routes(load_routes(plan.created_by_id)):
                    digest=generate_digest(spec,headers,rows,as_of=as_of,audit=audit)
            if not isinstance(digest,dict) or not isinstance(digest.get('text'),str) or not digest['text'].strip():
                raise ValueError('EnGenie 摘要生成失败，本次未发送。')
            digest={**digest,'language':spec['digest']['language'],'settings':spec['digest']}
            digest['report_fingerprint']=report_fingerprint(headers,rows)
            if spec['digest'].get('include_source_links'):
                from .report_presentation import extract_source_links
                digest['source_links']=extract_source_links(headers,rows)
        delivery.digest=digest or judged_digest or {}
        report_html=None
        if digest and spec['digest'].get('email_format') in ('html_attachment','html_link'):
            from .report_presentation import render_html_report
            report_html=render_html_report(spec,headers,rows,digest,source_links=digest.get('source_links'),audit=audit)
        delivery.html_content=report_html.encode('utf-8') if report_html else b''
        delivery.content=(workbook(spec['title'],headers,rows,audit,digest=digest) if digest
                          else workbook(spec['title'],headers,rows,audit));delivery.filename='EnGenie-report.xlsx'
        delivery.expires_at=timezone.now()+timedelta(days=7)
        if not entry.filter(status='preparing').update(
                content=delivery.content,html_content=delivery.html_content,digest=delivery.digest,
                filename=delivery.filename,expires_at=delivery.expires_at,tracker_scope=delivery.tracker_scope):
            if scheduled and trigger:
                from .report_conditions import release_trigger
                release_trigger(plan,delivery)
            return entry.first()
        chosen = selection or spec.get('delivery')
        channel = (chosen or select_destination(destination(plan))).get('kind')
        external = channel != 'desktop'
        from .desktop_reports import publish
        with transaction.atomic():
            current = (FeedReportPlan.objects.select_for_update(of=('self',))
                       .select_related('tracker__kb', 'feed__kb', 'created_by').get(pk=plan.pk))
            current_source = plan_source(current)
            require_feed(current.created_by, current_source)
            if (current.created_by_id != plan.created_by_id or scheduled and not current.enabled
                    or (scheduled or run or channel == 'wechat') and current.updated_at != plan.updated_at):
                raise ValueError('报告配置已变更或停用，本次发送已取消。')
            if plan.tracker_id and not scope_accessible(current_source, delivery.tracker_scope):
                raise ValueError('追踪表可见数据已变更，请重新生成报告。')
            validate_report_visibility(current_source, spec)
            if scheduled and trigger:
                from .report_conditions import start_trigger_send
                start_trigger_send(plan,delivery)
            elif not FeedReportDelivery.objects.filter(pk=delivery.pk,status='preparing').update(status='sending',processing_started_at=timezone.now()):
                raise ValueError('报告发送已取消，本次未发送。')
            publish(delivery, spec, source)
            if channel == 'wechat':
                from . import wechat_reports
                if not delivery.digest.get('text'):
                    delivery.digest = {**delivery.digest, 'wechat_preview': wechat_reports.preview(spec, headers, rows)}
                entry.update(status=wechat_reports.WAITING, plan_revision=current.updated_at,
                             processing_started_at=None, digest=delivery.digest)
            elif not external:
                FeedReportDelivery.objects.filter(pk=delivery.pk).update(status='accepted')
        desktop_delivered = True
        if channel == 'wechat':
            wechat_reports.dispatch(delivery.pk)
            return entry.first()
        if not external:
            delivery.status = 'accepted'
            return delivery
        # The inbox and trigger claim have committed. A network failure cannot
        # retract the desktop report or produce a second notice on retry.
        config=select_destination(destination(current),chosen)
        config['url']=selected_workflow(config)
        html_mode=bool(digest and spec['digest'].get('email_format')=='html_attachment' and config.get('kind')=='email')
        require_html_attachment_mapping(config,spec.get('digest',{}))
        address=site_address(config)
        if not address['available'] and not html_mode:raise ValueError(address['reason'])
        link='' if html_mode else download_link(delivery,address['public_base'])
        body=(payload(config,spec,headers,rows,link,audit,digest=digest,html_content=report_html,
                      html_url=link+'?format=html' if link and report_html else '') if digest
              else payload(config,spec,headers,rows,link,audit))
        delivery.status='sending'
        post_workflow(config,body);delivery.status='accepted'
    except Exception as exc:
        if plan.writes_tracker:
            error = str(exc)[:400] if isinstance(exc, ValueError) else f'跨库分析未完成（{type(exc).__name__}）。'
            entry.filter(status='preparing').update(status='failed', error=error)
            return entry.first()
        if scheduled and trigger and not desktop_delivered:
            from .report_conditions import release_trigger
            release_trigger(plan,delivery)
        delivery.status='unknown' if delivery.status=='sending' else 'failed'
        delivery.error=str(exc)[:400] if isinstance(exc,ValueError) else '报告发送未完成（'+type(exc).__name__+'）。'
    fields = ['status', 'error']
    if plan.tracker_id and delivery.tracker_scope:
        fields.extend(['tracker_scope', 'digest'])
    updated = entry.update(**{field:getattr(delivery,field) for field in fields})
    return delivery if updated else None

def after_run(run):
    plan=FeedReportPlan.objects.filter(feed=run.feed,enabled=True,schedule_mode='after_collection').first()
    if plan:send(plan,run=run)

def run_due(now=None, *, workers=1):
    """Claim each report occurrence once; never run or depend on a collection."""
    from .feed_cron import CronSchedule
    from django.db.models import Exists, OuterRef, Q
    from .report_dispatch import dispatch
    now=now or timezone.now();results=[];queue=[]
    from .wechat_reports import expire
    expire()
    stale=now-timedelta(minutes=10)
    expired = Q(processing_started_at__lte=stale) | Q(processing_started_at__isnull=True, created_at__lte=stale)
    FeedReportDelivery.objects.filter(expired, status='sending').update(status='unknown',error='发送进程中断，结果未知；请检查工作流记录，不自动重试。')
    stale_runs = FeedReportDelivery.objects.filter(expired, status='preparing')
    stale_runs.filter(plan__writes_tracker=True).update(status='failed', error='分析进程中断，本次没有写入。')
    stale_runs.filter(plan__writes_tracker=False).update(status='failed', error='报告生成进程中断；本次未发送。')
    # Registration and dispatch are separated by a commit. Only pending
    # occurrences are known to have made no outbound attempt.
    busy = FeedReportDelivery.objects.filter(scheduled_for__isnull=False, status__in=['preparing', 'sending'])
    pending = (FeedReportDelivery.objects.filter(status='pending', scheduled_for__isnull=False)
               .exclude(plan_id__in=busy.values('plan_id'))
               .select_related('plan__tracker__kb', 'plan__feed__kb', 'plan__created_by')
               .defer('content', 'html_content', 'digest')
               .order_by('scheduled_for', 'pk')[:100])
    for delivery in list(pending):
        plan = delivery.plan
        changed = (plan.updated_at != delivery.plan_revision if delivery.plan_revision is not None
                   else plan.updated_at > delivery.created_at)
        if changed or not plan.enabled or plan.schedule_mode != 'cron':
            delivery.status = 'failed'
            delivery.error = '跨库分析计划已变更或暂停，本次没有写入。' if plan.writes_tracker else '报告配置已变更或停用，本次发送已取消。'
            if FeedReportDelivery.objects.filter(pk=delivery.pk, status='pending').update(status=delivery.status,error=delivery.error):
                results.append(delivery)
            continue
        queue.append(delivery)
    outstanding = (FeedReportDelivery.objects.filter(plan_id=OuterRef('pk'), status='pending', scheduled_for__isnull=False)
                   .exclude(pk__in=[delivery.pk for delivery in queue]))
    ids = list(FeedReportPlan.objects.filter(~Exists(outstanding), ~Exists(busy.filter(plan_id=OuterRef('pk'))),
                                           enabled=True, schedule_mode='cron', next_run_at__lte=now)
               .order_by('next_run_at', 'pk').values_list('pk', flat=True)[:100])
    for plan_id in ids:
        with transaction.atomic():
            plan=FeedReportPlan.objects.select_for_update(of=('self',)).select_related('feed__kb','tracker__kb','created_by').filter(pk=plan_id).first()
            if plan is None:continue
            due=plan.next_run_at
            if not plan.enabled or plan.schedule_mode!='cron' or due is None or due>now:continue
            error=''
            try:
                require_feed(plan.created_by,plan_source(plan))
                next_at=CronSchedule(plan.cron,plan.timezone).next_after(now)
            except ValueError as exc:next_at=None;error=str(exc)
            moved=FeedReportPlan.objects.filter(pk=plan.pk,enabled=True,schedule_mode='cron',next_run_at=due).update(next_run_at=next_at,**({'enabled':False} if error else {}))
            if not moved:continue
            delivery,created=FeedReportDelivery.objects.get_or_create(plan=plan,request_key='schedule:'+due.isoformat(),defaults={'scheduled_for':due, 'plan_revision':plan.updated_at})
        if not created:continue
        if error:
            delivery.status='failed';delivery.error=error
            if not FeedReportDelivery.objects.filter(pk=delivery.pk).update(status='failed',error=error):
                continue
            results.append(delivery)
        else:
            queue.append(delivery)
    return results + dispatch(queue, send, workers)


def watch_reports(stop,interval=30,report_error=None):
    from django.db import close_old_connections
    from .report_dispatch import worker_count
    while not stop.is_set():
        close_old_connections()
        try:run_due(workers=worker_count())
        except Exception as exc:
            if report_error:report_error('Report scheduler tick failed: '+type(exc).__name__)
        finally:close_old_connections()
        stop.wait(interval)


def workflow_question_kind(field):
    import re
    if field.get('workflow_kind') in ('email','teams'):return field['workflow_kind']
    key=field.get('key','').lower()
    if re.search(r'(^|_)(teams?|channel)(_|$)',key):return 'teams'
    if re.search(r'(^|_)(email|mail)(_|$)',key):return 'email'
    label=field.get('label','').lower().split('。',1)[0]
    teams=bool(re.search(r'teams|频道',label));email=bool(re.search(r'email|邮件|邮箱',label))
    return ('teams' if teams else 'email') if teams!=email else None


def is_workflow_question(field):
    if field.get('workflow_kind') in ('email','teams') and field.get('type')=='url':return True
    key=field.get('key','').lower();label=field.get('label','').lower()
    return ('workflow' in key or 'webhook' in key) and ('url' in key or 'link' in key) or any(word in label for word in ('工作流','webhook','workflow')) and any(word in label for word in ('链接','地址','url','link'))


@transaction.atomic
def capture_question_answers(user,job,feedback,answers):
    """Use saved field metadata, not model-written labels, to bind sensitive answers."""
    import re
    if not isinstance(answers,list) or not 1<=len(answers)<=8:raise ValueError('问题回答格式无效。')
    fields={field['key']:field for field in job.preview.get('question_fields',[])}
    if not fields:raise ValueError('这些问题已失效，请刷新对话后回答。')
    seen=set()
    for answer in answers:
        if not isinstance(answer,dict) or answer.get('key') not in fields or answer['key'] in seen:raise ValueError('回答字段不属于当前问题或重复。')
        seen.add(answer['key']);field=fields[answer['key']];value=answer.get('value')
        if not isinstance(value,str) or len(value)>8000:raise ValueError('回答内容过长或格式无效。')
        from .connector_inputs import secret_field
        if not secret_field(field):value=value.strip()
        if field.get('required',True) and not value:raise ValueError('请填写：'+field['label'])
        safe=value
        if value and is_workflow_question(field):
            safe=capture_feedback(user,source_feed(job),value,kind_hint=workflow_question_kind(field))
        if value:feedback=feedback.replace(value,safe)
        # Examples embedded in a question label are not the user's capability URL.
        label=field['label'];safe_label=re.sub(r'https?://[^\s<>）)]+','[示例地址]',label)
        feedback=feedback.replace(label,safe_label)
    for key,field in fields.items():
        if field.get('required',True) and key not in seen:raise ValueError('请填写：'+field['label'])
    return feedback


def redundant_workflow_question(field,delivery):
    if delivery.get('kind') == 'wechat':
        return is_workflow_question(field) or field.get('key') in (
            'recipient','wechat_id','peer_id','public_base','report_site','report_site_url')
    if not is_workflow_question(field):return False
    expected=workflow_question_kind(field)
    if delivery.get('untyped_workflow_saved'):return True
    if expected:return expected in delivery.get('saved_workflow_types',[])
    return bool(delivery.get('workflow_saved') or delivery.get('kind') in INBOX_CHANNELS)


@transaction.atomic
def capture_feedback(user,feed,text,*,kind_hint=None):
    """Extract capability URLs before storing chat text or sending it to a model."""
    import re
    matches=re.findall(r'https://[^\s<>\]）)]+',text)
    urls=[url for url in matches if any(host in urlsplit(url).netloc for host in ('.environment.api.powerplatform.com','.logic.azure.com','.logic.azure.cn'))]
    if not urls:return text
    require_feed(user,feed);access.require_feed_builder(user,feed);plan=report_plan(feed,lock=True,create_for=user)
    config=_stored_destination(plan)
    bindings=workflow_bindings(config);url=workflow_url(urls[-1])
    hint_text=text
    for supplied_url in urls:hint_text=hint_text.replace(supplied_url,'')
    email_hint=bool(re.search(r'email|邮件|邮箱',hint_text,re.I));teams_hint=bool(re.search(r'teams|频道|群聊',hint_text,re.I))
    kind=kind_hint if kind_hint in ('email','teams') else ('email' if email_hint else 'teams') if email_hint!=teams_hint else None
    if kind:config['kind']=kind
    if kind in ('email','teams'):
        if kind == 'email' and bindings.get(kind) != url:
            config['html_attachments_supported'] = False
        bindings[kind]=url;config.update(url=url,url_kind=kind);config.pop('pending_url',None)
        config.pop(f'{kind}_profile', None)
    else:config.update(pending_url=url)
    config['workflows']=bindings
    email=re.search(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}',hint_text)
    if email:config['recipient']=email.group()
    plan.destination=_pack_destination(config)
    if not isinstance(feed, TrackerReportSource):
        plan.enabled=False
    plan.save()
    for url in urls:text=text.replace(url,'[工作流触发地址已加密保存]')
    return text

def question_fields(questions):
    """Validate a small, declarative question form; never accept model HTML."""
    import re
    if not isinstance(questions,list) or not 1<=len(questions)<=8:raise ValueError('请只询问1至8项缺失信息。')
    result=[];keys=set()
    for index,item in enumerate(questions):
        if not isinstance(item,dict):raise ValueError('问题格式无效。')
        key=item.get('key','answer_'+str(index));label=item.get('label');kind=item.get('type','text')
        if not isinstance(key,str) or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9_]{0,39}',key) or key in keys:raise ValueError('问题字段名无效或重复。')
        if not isinstance(label,str) or not 1<=len(label.strip())<=200:raise ValueError('请提供简短明确的问题。')
        if kind not in ('text','password','email','url','date','number','select','textarea'):raise ValueError('问题输入类型无效。')
        field={'key':key,'label':label.strip(),'type':kind,'required':item.get('required',True) is not False}
        from .connector_inputs import secret_field
        if secret_field(field):
            field['secret']=True
            if kind=='text' and not re.search(r'username|user_name|account|账号|帐号|账户|用户名',key+' '+label,re.I):field['type']='password'
        if item.get('workflow_kind') in ('email','teams'):field['workflow_kind']=item['workflow_kind']
        if kind=='select':
            options=item.get('options')
            if not isinstance(options,list) or not 1<=len(options)<=12 or any(not isinstance(value,str) or not 1<=len(value)<=100 for value in options):raise ValueError('请选择1至12项有效选项。')
            field['options']=list(dict.fromkeys(options))
        keys.add(key);result.append(field)
    return result
