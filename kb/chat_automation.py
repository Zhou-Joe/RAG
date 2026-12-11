"""Hand off a user request to a permission-checked builder. Model output is never executable."""
from __future__ import annotations

from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import access
from .models import ChatAutomation, ConnectorDraft


def proposal_tool(state):
    def propose_automation(kind: Literal["collect", "delivery", "collect_deliver", "cross"]) -> str:
        """Offer a chat action when asked to set up collection, delivery, both, or a scheduled cross-KB tracker.
        No network request, creation, approval or sending. Never claim a task is active. Use once per explicit request.
        """
        if kind not in ("collect", "delivery", "collect_deliver", "cross"):
            return "请选择采集、投递、采集并投递或跨库分析。"
        state["automation_kind"] = kind
        return "已提供对话内的任务入口，用户可用原始需求继续预览。没有运行或启用任务。"
    return propose_automation


def render_builder(request, template, context, **kwargs):
    embedded = request.GET.get("embed") == "1"
    response = render(request, template, {**context, "chat_embedded": embedded,
                                          "automation_embedded": embedded}, **kwargs)
    if embedded:
        response["X-Frame-Options"] = "SAMEORIGIN"
        response["Cache-Control"] = "private, no-store"
    return response


def builder_redirect(request, url):
    if request.GET.get("embed") == "1":
        parts = urlsplit(url)
        params = dict(parse_qsl(parts.query), embed="1")
        url = parts._replace(query=urlencode(params)).geturl()
    return redirect(url)


def lock_action(user, data):
    """Lock the original card during first submission. Two tabs must resume the same draft."""
    key = data.get("chat_answer")
    if not key:
        return None
    if not str(key).isdigit() or len(str(key)) > 18:
        raise Http404()
    action = get_object_or_404(ChatAutomation.objects.select_for_update().select_related(
        "answer__conversation"), pk=key, answer__role="ai", answer__completion_status="complete",
        answer__conversation__user=user)
    if not access.conversation_accessible(user, action.answer.conversation):
        raise Http404()
    if action.draft_id or action.design_id:
        raise ValueError("此对话已有任务，请从原消息继续。")
    return action


def bind(action, job):
    if action:
        action.draft = job
        action.save(update_fields=["draft"])


def draft_url(job):
    if job.tracker_plan_id:
        return reverse("kb:tracker_delivery", args=[job.kb.slug], query={"plan": job.tracker_plan_id})
    return reverse("kb:connector_builder", query={"draft": job.pk})


@login_required
@require_GET
@never_cache
def recent(request):
    if not access.can_use_kbs(request.user):
        raise Http404()
    from .connector_agent import authorize
    # Do not send prompts, credentials or preview data to the Q&A sidebar.
    jobs = (ConnectorDraft.objects.filter(user=request.user, created_via="chat", retain_context=True,
                                          revisions__isnull=True)
            .exclude(status="context_cleared")
            .select_related("user", "kb", "tracker_plan", "feed")
            .defer("events", "context_snapshot", "preview", "prompt", "feedback", "sample", "browser_state")
            .order_by("-updated_at", "-pk"))
    items = []
    for job in jobs[:40]:
        try:
            authorize(job)
        except ValueError:
            continue
        if job.feed_id and not access.can_edit_feed(request.user, job.feed):
            continue
        if job.status == "enabled" and not (job.tracker_plan_id or job.feed_id):
            continue
        kind = "collect_deliver" if job.collect_then_deliver else "collect"
        if job.tracker_plan_id or job.spec.get("kind") == "report" or job.digest_requested:
            kind = "delivery"
        items.append({"url": draft_url(job), "kind": kind, "name": job.kb.name if job.kb else "",
                      "status": job.status, "updated": job.updated_at.isoformat()})
        if len(items) == 12:
            break
    from django.db.models import Q
    from .digest_library_views import _plans
    from .models import DigestDesignDraft
    designs = (DigestDesignDraft.objects.filter(owner=request.user)
               .filter(Q(plan__isnull=True) | Q(plan__in=_plans(request.user)))
               .exclude(turns=[], active_turn={})
               .order_by("-updated_at", "-pk").values("pk", "plan_id", "updated_at", "active_turn__status")[:12])
    for design in designs:
        items.append({"url": reverse("kb:digest_design_draft", args=[design["pk"]]), "kind": "cross",
                      "name": "", "status": design["active_turn__status"] or ("enabled" if design["plan_id"] else "draft"),
                      "updated": design["updated_at"].isoformat()})
    items.sort(key=lambda item: item["updated"], reverse=True)
    return JsonResponse({"items": items[:12]})
