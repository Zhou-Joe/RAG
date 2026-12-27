"""Owner-scoped web interface for the Digest tracker designer."""
import json
import re
import uuid

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect
from .chat_automation import builder_redirect, render_builder, lock_action
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access, digest_design as design, digest_design_activity as activity, digest_documents, digest_sources
from .db_retry import retry_on_db_lock
from .digest_library_views import CreateForm, _plans, _schedule_initial
from .feed_cron import CronSchedule, cadence as _cadence
from .models import DigestDesignDraft, KnowledgeBase, KnowledgeBaseLink


class TurnForm(forms.Form):
    libraries = forms.ModelMultipleChoiceField(queryset=KnowledgeBase.objects.none(), label='来源知识库',
                                              widget=forms.CheckboxSelectMultiple)
    message = forms.CharField(max_length=2000, label='告诉 EnGenie 你的要求',
                              widget=forms.Textarea(attrs={'rows': 1, 'required': True, 'placeholder': '描述分析需求…'}))

    def __init__(self, *args, choices, **kwargs):
        super().__init__(*args, label_suffix='', **kwargs)
        self.fields['libraries'].queryset = choices

    def clean_libraries(self):
        result = self.cleaned_data['libraries']
        if len(result) < 2:
            raise forms.ValidationError('请选择至少两个来源知识库。')
        return result


@login_required
@never_cache
@require_http_methods(['GET'])
def documents(request):
    """Page through eligible files without loading their text or exposing other libraries."""
    user = request.user
    if not access.can_use_kbs(user):
        return JsonResponse({'error': '无法访问此来源库。'}, status=404)
    try:
        library = uuid.UUID(request.GET.get('library', ''))
        page = int(request.GET.get('page', 1))
        if page < 1 or page > (2**63 - 2) // 30:
            raise ValueError()
    except ValueError:
        return JsonResponse({'error': '来源库或页码无效。'}, status=400)
    kb = access.accessible_kbs(user).filter(pk=library).first()
    if not kb:
        return JsonResponse({'error': '无法访问此来源库。'}, status=404)
    if request.GET.get('schema') == '1':
        source = design.source_metadata(user, [kb], {})[0]
        return JsonResponse({'fields':source.get('fields', []), 'details':digest_sources.paths(source)})
    docs = digest_documents.selectable(user, kb)
    query = request.GET.get('q', '').strip()
    if query:
        docs = docs.filter(Q(original_name__icontains=query) | Q(description__icontains=query))
    start = (page - 1) * 30
    rows = list(docs.order_by('-created_at', 'pk').values_list('pk', 'original_name', 'created_at')[start:start + 31])
    return JsonResponse({'documents': [{'id': str(pk), 'name': name, 'added': added.isoformat()}
                                       for pk, name, added in rows[:30]],
                         'next_page': page + 1 if len(rows) > 30 else None})


def _drafts(user):
    return DigestDesignDraft.objects.filter(owner=user).select_related('owner', 'plan__tracker__kb')


def _manual_rules(post, ids, selections, previous):
    rules = {}
    for key in ids:
        if key in selections:
            continue
        prefix = 'source_' + key + '_'
        old = previous.get(key, {})
        if prefix + 'window' not in post:
            if old:
                rules[key] = old
            continue
        rule = {name:post[prefix+name].strip() for name in ('window','days','join_key')
                if post.get(prefix+name, '').strip()}
        if rule.get('window') == 'date':
            rule['date_field'] = post.get(prefix+'date_field', '').strip()
        if columns := post.get(prefix+'columns', '').strip():
            rule['columns'] = [v.strip() for v in columns.splitlines() if v.strip()]
        for flag in ('driver','batch_by_key'):
            if post.get(prefix+flag):
                rule[flag] = True
        for condition in post.get(prefix+'filters', '').splitlines():
            if condition.strip():
                name, separator, value = condition.partition('=')
                if not separator or not name.strip():
                    raise ValueError('筛选条件请按每行一条“字段=值”填写。')
                field = name.strip()
                prior = old.get('filters', {}).get(field)
                if field in rule.get('filters', {}):
                    raise ValueError('同一来源的同一字段只能设置一个等值筛选条件。')
                rendered = prior if isinstance(prior, str) else json.dumps(prior, ensure_ascii=False)
                rule.setdefault('filters', {})[field] = prior if prior is not None and rendered == value else value.strip()
        if rule:
            rules[key] = rule
    return rules


@retry_on_db_lock(base_delay=0.04, message=activity.INTERRUPTED)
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


@retry_on_db_lock(base_delay=0.04, message=activity.INTERRUPTED)
def _history(user, page, allowed):
    saved = _drafts(user).filter(Q(plan__isnull=True) | Q(plan__in=_plans(user))).exclude(
        turns=[], active_turn={}).order_by('-updated_at', 'pk')
    draft_page = Paginator(saved, 12).get_page(page)
    for item in draft_page:
        if set(item.source_ids) <= allowed and set(item.active_turn.get('sources', [])) <= allowed:
            item.display_title = (item.proposal.get('name') or item.active_turn.get('user') or
                                  (item.turns[-1]['user'] if item.turns else ''))
    return draft_page


@transaction.atomic
def _start(user, plan, token, chat_answer=None):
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
    if chat_answer:
        card = lock_action(user, {"chat_answer": chat_answer})
        card.kind = "cross"
        card.design = draft
        card.save(update_fields=["kind", "design"])
    return draft


def _join_probes(turns, proposal, ids, readable):
    """Compare the two latest readable designs with the same driver and libraries."""
    designs = (turn for turn in reversed(turns) if turn.get('proposal'))
    current = next(designs, {})
    if current.get('proposal') != proposal or set(current.get('sources', [])) != set(ids):
        return {}
    probe = current.get('join_probe', {})
    if not probe:
        return {}
    previous = next(designs, {})
    prior = previous.get('join_probe', {})
    comparable = (set(previous.get('sources', [])) == set(ids)
                  and prior.get('driver') == probe['driver'])
    def labels(data):
        return [{'name': readable[k].name, **v} for k, v in data.get('results', {}).items() if k in readable]
    return {'current': labels(probe), 'previous': labels(prior) if comparable else []}


def _graph_preview(plan, choices, allowed):
    """Mirror sync_source_links, without disclosing the rest of the user's graph."""
    links = {}
    if plan:
        output = plan.tracker.kb_id
        pairs = KnowledgeBaseLink.objects.filter(Q(left_id=output) | Q(right_id=output))
        for left, right, owner in pairs.values_list('left_id', 'right_id', 'digest_plan_id'):
            other = str(right if left == output else left)
            if other in allowed:
                links[other] = 'saved' if owner == plan.pk else 'conflict'
    return {
        'links': links,
        'trackers': [str(pk) for pk in choices.filter(tracker__enabled=True).values_list('pk', flat=True)],
        'missing': bool(plan and not set(plan.spec['sources']) <= allowed),
    }


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def designer(request, draft_id=None, plan_id=None):
    user = request.user

    def design_url(pk):
        return reverse("kb:digest_design_draft", args=[pk],
                       query={"embed": "1"} if request.GET.get("embed") == "1" else None)
    if not access.can_use_kbs(user):
        raise Http404()
    draft, plan = _resolve(user, draft_id, plan_id)
    activity.recover(draft)
    choices = access.accessible_kbs(user).order_by('name', 'pk')
    if plan:
        choices = choices.exclude(pk=plan.tracker.kb_id)
    allowed = {str(pk) for pk in choices.values_list('pk', flat=True)}
    run = draft.active_turn if draft else {}
    run_lost = not set(run.get('sources', [])) <= allowed
    if run_lost:
        run = {}
    if request.method == 'GET' and draft and request.GET.get('activity') == '1':
        return JsonResponse({'turn': {k: v for k, v in run.items() if k != 'document_ids'}, 'revision': draft.revision})
    if request.method == 'GET' and request.headers.get('X-Digest-Drafts') == '1':
        return render_builder(request, 'kb/_digest_draft_list.html', {
            'draft': draft, 'drafts': _history(user, request.GET.get('draft_page'), allowed),
        })
    source_ids = (draft.source_ids if draft and draft.revision else plan.spec['sources'] if plan else
                  [str(pk) for pk in choices.filter(slug=request.GET.get('kb')).values_list('pk', flat=True)])
    talking = request.method == 'POST' and request.POST.get('action') == 'talk'
    manual = request.method == 'POST' and request.POST.get('action') == 'manual'
    if manual:
        source_ids = request.POST.getlist('libraries')
    selections = design.selected_documents(draft, plan)
    seed = (next((turn['proposal'] for turn in reversed(design.readable_turns(draft, allowed))
                  if turn.get('proposal')), None) if draft and draft.revision > draft.applied_revision else None)
    seed = seed or design.active_proposal(plan)
    source_rules = {k:v for k,v in seed.get('source_rules', {}).items() if k in allowed}
    initial_turn = {'libraries': source_ids}
    if run and request.method == 'GET':
        initial_turn['libraries'] = run['sources']
        selections = run.get('document_ids', {})
        if run['status'] in ('failed', 'cancelled'):
            initial_turn['message'] = run['user']
    form = TurnForm(request.POST if talking else None, choices=choices, initial=initial_turn)
    manual_form = None
    error, sample, status = '', None, 200
    if request.method == 'POST':
        action = request.POST.get('action')
        try:
            try:
                revision = int(request.POST['revision'])
            except (KeyError, ValueError):
                raise design.StaleDesign(design.STALE) from None
            if draft and action == 'cancel':
                if not activity.cancel(draft, request.POST.get('run')):
                    raise design.StaleDesign(design.STALE)
                return redirect(design_url(draft.pk))
            if draft and draft.active_turn.get('status') == 'running':
                raise design.StaleDesign(design.STALE)
            if talking or manual:
                selections = digest_documents.posted(request.POST, selections)
            if draft and action == 'clear':
                with transaction.atomic():
                    current = _drafts(user).select_for_update(of=('self',)).get(pk=draft.pk)
                    design.require_revision(current, revision)
                    if current.active_turn.get('status') == 'running':
                        raise design.StaleDesign(design.STALE)
                    current.turns, current.active_turn, current.proposal = [], {}, {}
                    current.source_ids = current.plan.spec['sources'] if current.plan else []
                    current.revision += 1
                    current.applied_revision = current.revision
                    current.save(update_fields=['turns', 'active_turn', 'proposal', 'source_ids', 'revision',
                                                'applied_revision', 'updated_at'])
                return redirect(design_url(draft.pk))
            if action == 'talk':
                if form.is_valid():
                    selections = digest_documents.validate(user, form.cleaned_data['libraries'], selections)
                    if not draft:
                        draft = _start(user, plan, request.POST.get('token'), request.POST.get("chat_answer"))
                    ids = [str(kb.pk) for kb in form.cleaned_data['libraries']]
                    if request.headers.get('X-Digest-Background') == '1':
                        activity.start(draft, revision, ids, form.cleaned_data['message'], document_ids=selections)
                        return JsonResponse({'url': design_url(draft.pk)}, status=202)
                    design.talk(draft, revision, ids, form.cleaned_data['message'], document_ids=selections)
                    return redirect(design_url(draft.pk))
                status = 400
            elif manual:
                manual_form = CreateForm(request.POST, user=user)
                manual_form.fields['libraries'].queryset = choices
                if manual_form.is_valid():
                    data = manual_form.cleaned_data
                    selections = digest_documents.validate(user, data['libraries'], selections)
                    if not draft:
                        draft = _start(user, plan, data['token'].hex, request.POST.get("chat_answer"))
                    ids = [str(kb.pk) for kb in data['libraries']]
                    source_rules = _manual_rules(request.POST, ids, selections, source_rules)
                    data['source_rules'] = source_rules
                    if 'required_fields' in request.POST:
                        data['required_fields'] = [k.strip() for k in re.split(r'[,，、\n]',request.POST['required_fields'])
                                                   if k.strip()]
                    elif seed.get('required_fields'):
                        data['required_fields'] = seed['required_fields']
                    design.manual(draft, revision, ids, data, request.POST.get('base_stamp', ''), document_ids=selections)
                    return redirect(design_url(draft.pk))
                status = 400
            elif draft and action == 'preview':
                sample = design.preview(draft, revision)
            elif draft and action == 'apply':
                saved = design.apply(draft, revision)
                messages.success(request, '跨库分析方案已保存。' if plan else '结果知识库已创建，跨库分析计划已启用。')
                if request.GET.get("embed") == "1":
                    return builder_redirect(request, reverse("kb:digest_design_edit", args=[saved.pk]))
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
    if request.method == 'POST':
        allowed = {str(pk) for pk in choices.values_list('pk', flat=True)}
        run = draft.active_turn if draft and set(draft.active_turn.get('sources', [])) <= allowed else {}
    turns = design.readable_turns(draft, allowed) if draft else []
    permitted = bool(draft and set(draft.source_ids) <= allowed)
    proposed = bool(permitted and draft.proposal and draft.revision > draft.applied_revision)
    stale = proposed and draft.base_stamp != design.stamp(plan)
    proposal = draft.proposal if proposed else (design.active_proposal(plan) if plan else None)
    ids = draft.source_ids if proposed else plan.spec['sources'] if plan else []
    def permitted_scopes(scopes):
        return {key: value for key, value in scopes.items() if key in allowed}

    saved = permitted_scopes(plan.spec.get('document_ids', {})) if plan else {}
    proposal_docs = permitted_scopes(design.selected_documents(draft, plan)) if proposed else saved
    selections = permitted_scopes(selections)
    readable = {str(kb.pk): kb for kb in choices.filter(pk__in=set(ids) | selections.keys())}
    for key, kb in readable.items():
        kb.pinned_count = len(proposal_docs.get(key, []))
        kb.digest_rule = (proposal or {}).get('source_rules', {}).get(key)
    labels = {key: digest_documents.labels(user, readable[key], values)
              for key, values in selections.items() if key in readable}
    # Behind a prefix-stripping gateway the ASGI request path is internal.
    # Reverse every form target so the browser posts to the public mount.
    if draft:
        draft_url = reverse('kb:digest_design_draft', args=[draft.pk])
    elif plan:
        draft_url = reverse('kb:digest_design_edit', args=[plan.pk])
    else:
        draft_url = reverse('kb:digest_design_new')
    draft_page = _history(user, request.GET.get('draft_page'), allowed)
    if manual_form is None:
        initial = {}
        # A clarifying reply may have no proposal of its own. Keep the last readable draft.
        seed = proposal if proposed else seed
        if seed:
            initial = {**_schedule_initial(seed, seed['cron'], seed['zone']),
                       'name': seed['name'], 'fields': '，'.join(seed['fields'])}
        manual_form = CreateForm(user=user, initial=initial)
    context = {'manual_form': manual_form, 'manual': manual, 'base_stamp': design.stamp(plan),
               'source_rules': permitted_scopes(source_rules),
               'required_fields': request.POST.get('required_fields', '，'.join(seed.get('required_fields', []))),
               'enough_sources': len(allowed) >= 2, 'form': form, 'plan': plan, 'draft': draft, 'turns': turns, 'proposal': proposal,
               'source_labels': [readable.get(key) for key in ids],
               'join_probes': _join_probes(turns, proposal, ids, readable),
               'proposal_sources': [key for key in ids if key in allowed],
               'proposal_document_ids': proposal_docs, 'saved_document_ids': saved,
               'document_ids': selections, 'document_ids_json': json.dumps(selections, separators=(',', ':')),
               'document_labels': labels,
               'graph_preview': _graph_preview(plan, choices, allowed),
               'can_apply': proposed and not stale, 'stale': stale, 'preview': sample, 'error': error,
               'source_lost': run_lost or bool(draft and draft.source_ids and not permitted),
               'active_turn': {k: v for k, v in run.items() if k != 'document_ids'}, 'is_running': run.get('status') == 'running',
               'activity_log': [turn.get('events', []) for turn in turns],
               'token': draft.pk if draft else uuid.uuid4(), 'draft_url': draft_url,
               'drafts': draft_page}
    if proposal:
        schedule = CronSchedule(proposal['cron'], proposal['zone'])
        cadence, clock = _cadence(schedule)
        context.update(cadence=cadence, clock=clock, window=design.WINDOWS[proposal['tracker_window']],
                       next_example=schedule.next_after(timezone.now()).astimezone(schedule.zone))
    if request.GET.get("embed") == "1":
        context["draft_url"] += "?embed=1"
    return render_builder(request, 'kb/digest_design.html', context, status=status)
