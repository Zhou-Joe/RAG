"""Owner-scoped web interface for the Digest tracker designer."""
import uuid

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, OperationalError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access, digest_design as design
from .digest_library_views import CreateForm, _plans, _schedule_initial
from .feed_cron import CronSchedule
from .models import DigestDesignDraft, KnowledgeBase


class TurnForm(forms.Form):
    libraries = forms.ModelMultipleChoiceField(queryset=KnowledgeBase.objects.none(), label='来源知识库',
                                              widget=forms.CheckboxSelectMultiple)
    message = forms.CharField(max_length=2000, label='告诉 EnGenie 你的要求',
                              widget=forms.Textarea(attrs={'rows': 3, 'required': True}))

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, label_suffix='', **kwargs)
        self.fields['libraries'].queryset = choices

    def clean_libraries(self):
        result = self.cleaned_data['libraries']
        if len(result) < 2:
            raise forms.ValidationError('请选择至少两个来源知识库。')
        return result


def _drafts(user):
    return DigestDesignDraft.objects.filter(owner=user).select_related('owner', 'plan__tracker__kb')


def _resolve(user, draft_id, plan_id):
    if draft_id:
        draft = get_object_or_404(_drafts(user), pk=draft_id)
        if draft.plan_id and not _plans(user).filter(pk=draft.plan_id).exists():
            raise Http404()
        return draft, draft.plan
    if plan_id:
        plan = get_object_or_404(_plans(user), pk=plan_id)
        return _drafts(user).filter(plan=plan).first(), plan
    return None, None


def _start(user, plan, token):
    try:
        draft_id = uuid.UUID(token)
    except (ValueError, TypeError, AttributeError):
        raise design.StaleDesign(design.STALE) from None
    if plan:
        draft, _ = DigestDesignDraft.objects.get_or_create(plan=plan, defaults={'owner': user, 'id': draft_id})
    else:
        draft, _ = DigestDesignDraft.objects.get_or_create(pk=draft_id, defaults={'owner': user})
    if draft.owner_id != user.pk or draft.plan_id != (plan.pk if plan else None):
        raise Http404()
    return draft


def _cadence(schedule):
    if len(schedule.hours) != 1 or len(schedule.minutes) != 1:
        return '自定义周期', ''
    clock = f'{min(schedule.hours):02}:{min(schedule.minutes):02}'
    if schedule.fields[2:4] == ['*', '*']:
        if schedule.dow == set(range(7)):
            return '每天', clock
        if schedule.dow == {1, 2, 3, 4, 5}:
            return '每个工作日', clock
        if len(schedule.dow) == 1:
            return ('每周日', '每周一', '每周二', '每周三', '每周四', '每周五', '每周六')[min(schedule.dow)], clock
    if schedule.fields[2:] == ['1', '*', '*']:
        return '每月一日', clock
    return '自定义周期', ''


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def designer(request, draft_id=None, plan_id=None):
    user = request.user
    if not access.can_use_kbs(user):
        raise Http404()
    draft, plan = _resolve(user, draft_id, plan_id)
    choices = access.accessible_kbs(user).order_by('name', 'pk')
    if plan:
        choices = choices.exclude(pk=plan.tracker.kb_id)
    source_ids = (draft.source_ids if draft and draft.revision else plan.spec['sources'] if plan else
                  [str(pk) for pk in choices.filter(slug=request.GET.get('kb')).values_list('pk', flat=True)])
    talking = request.method == 'POST' and request.POST.get('action') == 'talk'
    manual = request.method == 'POST' and request.POST.get('action') == 'manual'
    if manual:
        source_ids = request.POST.getlist('libraries')
    form = TurnForm(request.POST if talking else None, choices=choices, initial={'libraries': source_ids})
    manual_form = None
    error, sample, status = '', None, 200
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            try:
                revision = int(request.POST['revision'])
            except (KeyError, ValueError):
                raise design.StaleDesign(design.STALE) from None
            if action == 'talk':
                if form.is_valid():
                    if not draft:
                        draft = _start(user, plan, request.POST.get('token'))
                    design.talk(draft, revision, [str(kb.pk) for kb in form.cleaned_data['libraries']],
                                form.cleaned_data['message'])
                    return redirect('kb:digest_design_draft', draft_id=draft.pk)
                status = 400
            elif manual:
                manual_form = CreateForm(request.POST, user=user)
                manual_form.fields['libraries'].queryset = choices
                if manual_form.is_valid():
                    data = manual_form.cleaned_data
                    if not draft:
                        draft = _start(user, plan, data['token'].hex)
                    ids = [str(kb.pk) for kb in data['libraries']]
                    design.manual(draft, revision, ids, data, request.POST.get('base_stamp', ''))
                    return redirect('kb:digest_design_draft', draft_id=draft.pk)
                status = 400
            elif draft and action == 'preview':
                sample = design.preview(draft, revision)
            elif draft and action == 'apply':
                saved = design.apply(draft, revision)
                messages.success(request, '跨库分析方案已保存。' if plan else '结果知识库已创建，跨库分析计划已启用。')
                return redirect('kb:digest_library_plan', plan_id=saved.pk)
            else:
                raise Http404()
        except design.StaleDesign as exc:
            error, status = str(exc), 409
        except IntegrityError:
            error, status = design.STALE, 409
        except OperationalError as exc:
            if not any(reason in str(exc).lower() for reason in ('locked', 'deadlock', 'could not serialize')):
                raise
            error, status = design.STALE, 409
        except ValueError as exc:
            error, status = str(exc), 400
        if draft:
            draft, plan = _resolve(user, draft.pk, None)
    allowed = {str(pk) for pk in choices.values_list('pk', flat=True)}
    turns = design.readable_turns(draft, allowed) if draft else []
    permitted = bool(draft and set(draft.source_ids) <= allowed)
    proposed = bool(permitted and draft.proposal and draft.revision > draft.applied_revision)
    stale = proposed and draft.base_stamp != design.stamp(plan)
    proposal = draft.proposal if proposed else (design.active_proposal(plan) if plan else None)
    ids = draft.source_ids if proposed else plan.spec['sources'] if plan else []
    readable = {str(kb.pk): kb for kb in choices.filter(pk__in=ids)}
    # Behind a prefix-stripping gateway the ASGI request path is internal.
    # Reverse every form target so the browser posts to the public mount.
    if draft:
        draft_url = reverse('kb:digest_design_draft', args=[draft.pk])
    elif plan:
        draft_url = reverse('kb:digest_design_edit', args=[plan.pk])
    else:
        draft_url = reverse('kb:digest_design_new')
    draft_page = None
    if not draft and not plan:
        saved = DigestDesignDraft.objects.filter(owner=user, plan__isnull=True, revision__gt=0).order_by('-updated_at')
        draft_page = Paginator(saved, 12).get_page(request.GET.get('draft_page'))
        for item in draft_page:
            if set(item.source_ids) <= allowed:
                item.display_title = item.proposal.get('name') or (item.turns[-1]['user'] if item.turns else '')
    if manual_form is None:
        initial = {}
        # A clarifying reply may have no proposal of its own. Keep the last readable draft.
        seed = proposal
        if not proposed and draft and draft.revision > draft.applied_revision:
            seed = next((turn['proposal'] for turn in reversed(turns) if turn.get('proposal')), proposal)
        if seed:
            initial = {**_schedule_initial(seed, seed['cron'], seed['zone']),
                       'name': seed['name'], 'fields': '，'.join(seed['fields'])}
        manual_form = CreateForm(user=user, initial=initial)
    context = {'manual_form': manual_form, 'manual': manual, 'base_stamp': design.stamp(plan),
               'enough_sources': len(allowed) >= 2, 'form': form, 'plan': plan, 'draft': draft, 'turns': turns, 'proposal': proposal,
               'source_labels': [readable.get(key) for key in ids], 'proposal_sources': ids,
               'can_apply': proposed and not stale, 'stale': stale, 'preview': sample, 'error': error,
               'source_lost': bool(draft and draft.source_ids and not permitted),
               'token': draft.pk if draft else uuid.uuid4(), 'draft_url': draft_url,
               'drafts': draft_page}
    if proposal:
        schedule = CronSchedule(proposal['cron'], proposal['zone'])
        cadence, clock = _cadence(schedule)
        context.update(cadence=cadence, clock=clock, window=design.WINDOWS[proposal['tracker_window']],
                       next_example=schedule.next_after(timezone.now()).astimezone(schedule.zone))
    return render(request, 'kb/digest_design.html', context, status=status)
