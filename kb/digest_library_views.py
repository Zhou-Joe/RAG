import re
import uuid

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access
from .digest_libraries import RUN_TIME, create_plan, sources
from .feed_cron import CronSchedule
from .models import FeedReportDelivery, FeedReportPlan, KnowledgeBase


class ScheduleForm(forms.Form):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, label_suffix='', **kwargs)

    frequency = forms.ChoiceField(label='频率', choices=[
        ('* * *', '每天'), ('* * mon-fri', '每个工作日'), ('* * mon', '每周一'), ('1 * *', '每月一日')])
    clock = forms.TimeField(label='运行时间', initial='08:00', input_formats=['%H:%M'],
                            widget=forms.TimeInput(format='%H:%M', attrs={'type': 'time'}))
    zone = forms.CharField(label='时区', initial=settings.TIME_ZONE, max_length=64)
    days = forms.IntegerField(label='回看天数（含运行当天）', initial=7, min_value=1, max_value=366)
    tracker_window = forms.ChoiceField(label='追踪表数据范围', required=False, initial='added', choices=[
        ('added', '期间新增的记录'), ('updated', '期间更新的记录'), ('all', '截至运行时的全部记录')])
    instructions = forms.CharField(label='分析要求', max_length=2000, widget=forms.Textarea(attrs={'rows': 3}))
    totals_only = forms.BooleanField(label='追踪表仅取各数值列的汇总统计', required=False)

    def clean(self):
        data = super().clean()
        data['tracker_window'] = data.get('tracker_window') or 'added'
        if all(key in data for key in ('frequency', 'clock', 'zone')):
            clock = data['clock']
            data['cron'] = f"{clock.minute} {clock.hour} {data['frequency']}"
            try:
                CronSchedule(data['cron'], data['zone'])
            except ValueError as exc:
                self.add_error('zone', str(exc))
        return data


class CreateForm(ScheduleForm):
    libraries = forms.ModelMultipleChoiceField(label='来源知识库', queryset=KnowledgeBase.objects.none(),
                                               widget=forms.CheckboxSelectMultiple)
    name = forms.CharField(label='结果知识库名称', max_length=100)
    fields = forms.CharField(label='结果列（用逗号分隔）', initial='分析摘要', max_length=2000)
    token = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['libraries'].queryset = access.accessible_kbs(user).order_by('name', 'pk')

    def clean_libraries(self):
        libraries = self.cleaned_data['libraries']
        if len(libraries) < 2:
            raise forms.ValidationError('请选择至少两个来源知识库。')
        return libraries

    def clean_fields(self):
        fields = [s.strip() for s in re.split(r'[,，、\n]', self.cleaned_data['fields'])]
        if (not 1 <= len(fields) <= 24 or len(set(fields)) != len(fields) or RUN_TIME in fields
                or any(not name or len(name) > 80 or name.startswith(('_', '$')) for name in fields)):
            raise forms.ValidationError('请填写 1 至 24 个不同的列名。分析时间由系统填写。')
        return fields


def _plans(user):
    return FeedReportPlan.objects.filter(created_by=user, writes_tracker=True, tracker__kb__created_by=user,
        tracker__kb__visibility='individual').select_related('tracker__kb').order_by('-updated_at', 'pk')


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def index(request):
    preselected = access.accessible_kbs(request.user).filter(slug=request.GET.get('kb')).values_list('pk', flat=True)
    form = CreateForm(request.POST if request.method == 'POST' else None, user=request.user,
                      initial={'libraries': list(preselected)})
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            plan = create_plan(request.user, data['libraries'], data['name'], data['instructions'], data['fields'],
                data['days'], data['cron'], data['zone'], data['totals_only'],
                tracker_window=data['tracker_window'], plan_id=data['token'])
        except ValueError as exc:
            form.add_error(None, str(exc))
        except IntegrityError:
            plan = _plans(request.user).filter(pk=data['token']).first()
            if plan is None:
                raise
            return redirect('kb:digest_library_plan', plan_id=plan.pk)
        else:
            return redirect('kb:digest_library_plan', plan_id=plan.pk)
    return render(request, 'kb/digest_libraries.html', {'form': form, 'plans': _plans(request.user)})


def _initial(plan):
    minute, hour, *calendar = plan.cron.split()
    return {'frequency': ' '.join(calendar), 'clock': f'{int(hour):02}:{int(minute):02}', 'zone': plan.timezone,
            **{key: plan.spec[key] for key in ('days', 'instructions', 'totals_only', 'tracker_window')}}


@transaction.atomic
def _change(user, plan_id, action, form, token):
    plan = get_object_or_404(_plans(user).select_for_update(of=('self',)), pk=plan_id)
    if action == 'pause':
        plan.enabled, plan.next_run_at = False, None
    elif action in ('resume', 'run', 'settings'):
        if action != 'settings' or plan.enabled:
            if not plan.tracker.enabled:
                raise ValueError('请先启用结果追踪表。')
            sources(user, plan.spec['sources'])
        if action == 'run':
            if not plan.enabled:
                raise ValueError('请先恢复计划再运行。')
            try:
                key = uuid.UUID(token)
            except (ValueError, TypeError, AttributeError):
                raise ValueError('运行请求已失效，请刷新页面。') from None
            FeedReportDelivery.objects.get_or_create(plan=plan, request_key=f'manual:{key}',
                defaults={'scheduled_for': timezone.now(), 'plan_revision': plan.updated_at})
            return '本次分析已排队。'
        if action == 'settings':
            data = form.cleaned_data
            plan.spec = {**plan.spec, **{key: data[key] for key in ('days', 'instructions', 'totals_only', 'tracker_window')}}
            plan.cron, plan.timezone = data['cron'], data['zone']
        else:
            plan.enabled = True
        plan.next_run_at = CronSchedule(plan.cron, plan.timezone).next_after(timezone.now()) if plan.enabled else None
    else:
        raise Http404()
    plan.save(update_fields=['spec', 'cron', 'timezone', 'enabled', 'next_run_at', 'updated_at'])
    return '计划已更新。'


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def detail(request, plan_id):
    plan = get_object_or_404(_plans(request.user), pk=plan_id)
    action = request.POST.get('action')
    form = ScheduleForm(request.POST if action == 'settings' else None, initial=_initial(plan))
    if request.method == 'POST' and (action != 'settings' or form.is_valid()):
        try:
            message = _change(request.user, plan_id, action, form, request.POST.get('token'))
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, message)
        return redirect('kb:digest_library_plan', plan_id=plan_id)
    history = plan.deliveries.only('scheduled_for', 'status', 'error', 'digest').order_by('-scheduled_for', '-pk')
    runs = Paginator(history, 15).get_page(request.GET.get('page'))
    context = {'plan': plan, 'runs': runs, 'pending': any(run.status in ('pending', 'preparing') for run in runs)}
    if request.method == 'GET' and request.GET.get('history') == '1':
        return render(request, 'kb/_digest_library_history.html', context)
    available = access.accessible_kbs(request.user).filter(pk__in=plan.spec['sources'])
    by_id = {str(kb.pk): kb for kb in available}
    context.update(form=form, libraries=[by_id.get(key) for key in plan.spec['sources']], run_token=uuid.uuid4())
    return render(request, 'kb/digest_library_plan.html', context)
