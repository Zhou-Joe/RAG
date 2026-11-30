"""从知识库追踪表创建、配置并继续自己的投递计划。"""
from __future__ import annotations

import json
import uuid

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from . import access, collector_api, feed_reports, report_controls
from .connector_views import _json, _response_language
from .models import FeedReportPlan, KbTracker
from .report_sources import TrackerReportSource


def _tracker(user, slug, *, lock=False):
    trackers = KbTracker.objects.select_related("kb")
    if lock:
        trackers = trackers.select_for_update()
    tracker = get_object_or_404(trackers, kb__slug=slug, enabled=True)
    if not access.can_manage_kb(user, tracker.kb):
        raise Http404()
    return tracker


@login_required
@require_GET
def page(request, slug):
    tracker = _tracker(request.user, slug)
    plans = tracker.report_plans.filter(created_by=request.user).order_by("-updated_at", "pk")
    selected = request.GET.get("plan")
    if selected:
        try:
            plan_id = uuid.UUID(selected)
        except ValueError:
            raise Http404() from None
        current = get_object_or_404(plans, pk=plan_id)
    else:
        current = None if request.GET.get("new") == "1" else plans.first()
    latest = current.tracker_drafts.order_by("-created_at", "-pk").first() if current else None
    response = render(request, "kb/connector.html", {
        "editing_tracker": tracker, "tracker_plans": plans, "tracker_plan": current,
        "tracker_plan_id": current.pk if current else uuid.uuid4(),
        "tracker_thread": latest,
        "tracker_state": report_controls.state(TrackerReportSource(current), request.user) if current else {},
    })
    response["Cache-Control"] = "private, no-store"
    return response


@transaction.atomic
def _change(request, slug, plan_id, data):
    tracker = _tracker(request.user, slug, lock=True)
    action = data.get("action", "start")
    if action not in ("settings", "start", "pause", "resume"):
        raise ValueError("不支持的投递操作。")
    plan = FeedReportPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        if action not in ("settings", "start"):
            raise Http404()
        plan = FeedReportPlan.objects.create(pk=plan_id, tracker=tracker, created_by=request.user)
    elif plan.tracker_id != tracker.pk or plan.created_by_id != request.user.pk:
        raise Http404()
    source = TrackerReportSource(plan)
    if action in ("pause", "resume"):
        return report_controls.change(request.user, source, data)
    feed_reports.remember_request_site(request.user, source, request)
    if action == "settings":
        feed_reports.save_workflow_settings(request.user, source, data)
        return {"ok": True, "report": report_controls.state(source, request.user)}
    # 网络重试与两个浏览器标签都应接续原会话。
    job = plan.tracker_drafts.order_by("-created_at", "-pk").first()
    if job is not None:
        return {"ok": True, "job": _json(job), "resume": True}
    job = collector_api.create_draft(user=request.user, kb=tracker.kb, tracker_plan=plan,
                                     requirement=data.get("prompt", ""), allow_private=False,
                                     conversation=True, response_language=_response_language(request))
    return {"ok": True, "job": _json(job)}


@login_required
@require_POST
def action(request, slug, plan_id):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError("投递配置格式无效。")
        result = _change(request, slug, plan_id, data)
        return JsonResponse(result, headers={"Cache-Control": "private, no-store"})
    except (ValueError, TypeError, AttributeError) as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
