"""从知识库追踪表创建、配置并继续自己的投递计划。"""
from __future__ import annotations

import json
import uuid

from accounts.teams_workflows import choices_for, email_choice_for
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Case, F, IntegerField, Q, Value, When
from django.db.models.functions import Coalesce
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from . import access, collector_api, feed_reports, report_controls, chat_automation
from .connector_views import _json, _response_language
from .models import Document, FeedReportPlan, KbTracker, KnowledgeBase, KnowledgeFeed
from .report_sources import TrackerReportSource, scope_accessible


def _tracker(user, slug, *, lock=False):
    trackers = KbTracker.objects.select_related("kb")
    if lock:
        trackers = trackers.select_for_update()
    tracker = get_object_or_404(trackers, kb__slug=slug)
    if not access.can_manage_kb(user, tracker.kb):
        raise Http404()
    return tracker


RUNS_PER_PAGE = 15


@login_required
@require_GET
@never_cache
def digest_start(request):
    managed = access.managed_kbs(request.user)
    trackers = managed.filter(tracker__enabled=True).order_by("name", "pk")
    feeds = KnowledgeFeed.objects.filter(kb__in=managed.filter(is_folder=True),
                                         created_by=request.user).order_by("kb__name", "name", "pk")
    sources = [{"name": name, "kb": slug, "kind": "追踪表",
                "url": reverse("kb:tracker_delivery", args=[slug], query={"edit": "digest"})}
               for name, slug in trackers.values_list("name", "slug")]
    from .report_documents import text_documents
    doc_roots = (text_documents(Document.objects.filter(access.visible_q(request.user, "kb__")))
                 .order_by().annotate(root=Coalesce("kb__parent_id", "kb_id")).values("root"))
    document_libraries = managed.filter(pk__in=doc_roots).exclude(tracker__enabled=True)
    sources.extend({"name": name, "kb": slug, "kind": "知识库文档",
                    "url": reverse("kb:tracker_delivery", args=[slug], query={"edit": "digest"})}
                   for name, slug in document_libraries.order_by("name", "pk").values_list("name", "slug"))
    sources.extend({"name": name, "library": library, "kb": slug, "kind": "自动任务",
                    "url": reverse("kb:connector_builder", query={"feed": pk, "edit": "digest"})}
                   for pk, name, library, slug in feeds.values_list("pk", "name", "kb__name", "kb__slug"))
    scope = request.GET.get("kb")
    scoped = [source for source in sources if source["kb"] == scope]
    choices = scoped or sources
    if request.GET.get("new") == "1" or request.GET.get("embed") == "1":
        for choice in choices:
            if choice["kind"] != "自动任务":
                choice["url"] += "&new=1"
    cross_library = access.accessible_kbs(request.user).order_by().values('pk')[1:2].exists()
    if len(choices) == 1 and (scoped or not scope and not cross_library):
        return chat_automation.builder_redirect(request, choices[0]["url"])
    return chat_automation.render_builder(request, "kb/digest_sources.html", {"sources": choices, "cross_library": cross_library,
                  "other_sources": bool(scope and not scoped and choices)})


def _overview(source, state):
    plan = source.plan
    latest = plan.tracker_drafts.filter(user_id=plan.created_by_id).order_by("-created_at", "-pk").values(
        "status", "spec", valid=F("preview__valid"), scope=F("preview__tracker_scope")).first()
    draft = latest if (latest and latest["status"] == "ready" and latest["valid"]
                       and latest["spec"].get("kind") == "report") else None
    approved = state["has_report"]
    spec = plan.spec if approved else (draft["spec"] if draft else {})
    phase = "approved" if approved else "preview" if draft else "draft"
    shown = feed_reports.visible_report_spec(source, spec) if spec else {}
    if phase == "preview" and not scope_accessible(source, draft["scope"]):
        shown = {}
    destination = report_controls.selection(plan) if approved else (shown.get("delivery") or {})
    return {
        "phase": phase, "pending_changes": bool(approved and draft), "restricted": bool(spec and not shown),
        "conditional": bool(spec.get("trigger")), "uses_documents": bool(spec.get("documents")),
        "title": shown.get("title", ""), "schedule": state["schedule"] if approved else shown.get("schedule", {}),
        "range": shown.get("range", {}), "fields": feed_reports.output_headers(shown),
        "digest_enabled": bool(shown.get("digest", {}).get("enabled")),
        "trigger": shown.get("trigger"), "kind": destination.get("kind") or state.get("kind"),
        "recipient": destination.get("recipient", state.get("recipient", "")),
    }


def _run_page(source, before=None):
    runs = source.plan.deliveries.exclude(status="preview")
    if before:
        try:
            cursor_id = uuid.UUID(before)
        except (ValueError, TypeError):
            raise Http404() from None
        cursor = get_object_or_404(runs.only("pk", "created_at"), pk=cursor_id)
        runs = runs.filter(Q(created_at__lt=cursor.created_at) | Q(created_at=cursor.created_at, pk__lt=cursor.pk))
    # Fetch only the small audit fields. Attachments, tokens and full generated reports stay out of history.
    rows = list(runs.order_by("-created_at", "-pk").values(
        "pk", "created_at", "scheduled_for", "expires_at", "status", "request_key", "error", "tracker_scope",
        inbox_id=F("desktop_notice__id"), decision_reason=F("digest__decision__reason"))[:RUNS_PER_PAGE + 1])
    items, scopes = [], {}
    for row in rows[:RUNS_PER_PAGE]:
        scope = row["tracker_scope"] or {}
        key = json.dumps(scope, sort_keys=True)
        if key not in scopes:
            scopes[key] = scope_accessible(source, scope)
        visible = scopes[key]
        items.append({
            "id": str(row["pk"]), "created_at": row["created_at"].isoformat(),
            "scheduled_for": row["scheduled_for"].isoformat() if row["scheduled_for"] else None,
            "origin": "scheduled" if row["scheduled_for"] else "test" if row["request_key"].startswith("test:") else "manual",
            "status": row["status"], "error": row["error"] if visible else "",
            "inbox_url": reverse("kb:desktop_report", args=[row["inbox_id"]]) if (source.tracker.enabled or "documents" in scope) and visible and row["inbox_id"] and
                row["expires_at"] and row["expires_at"] > timezone.now() else "",
            "reason": row["decision_reason"] if visible and isinstance(row["decision_reason"], str) else "",
            "restricted": bool(scope and not visible),
            "detail_unavailable": bool(not scope and (row["error"] or row["decision_reason"])),
        })
    return {"items": items, "next": items[-1]["id"] if len(rows) > RUNS_PER_PAGE else None}


@login_required
@require_GET
def activity(request, slug, plan_id):
    tracker = _tracker(request.user, slug)
    plan = get_object_or_404(tracker.report_plans.filter(writes_tracker=False).select_related("tracker__kb", "created_by"),
                             pk=plan_id, created_by=request.user)
    source = TrackerReportSource(plan)
    result = {"ok": True, "tracker_enabled": tracker.enabled, "plan_editable": plan.source_enabled, "runs": _run_page(source, request.GET.get("before"))}
    if not request.GET.get("before"):
        state = report_controls.state(source, request.user)
        result.update(report=state, overview=_overview(source, state))
    return JsonResponse(result, headers={"Cache-Control": "private, no-store"})


@login_required
@require_GET
def page(request, slug):
    kb = get_object_or_404(KnowledgeBase.objects.select_related("tracker"), slug=slug)
    if not access.can_manage_kb(request.user, kb):
        raise Http404()
    tracker = getattr(kb, "tracker", None)
    plans = FeedReportPlan.objects.filter(tracker__kb=kb, created_by=request.user, writes_tracker=False).annotate(priority=Case(
        When(enabled=True, then=Value(0)), When(spec__kind="report", then=Value(1)),
        default=Value(2), output_field=IntegerField())).order_by("priority", "-updated_at", "pk")
    selected = request.GET.get("plan")
    if selected:
        try:
            plan_id = uuid.UUID(selected)
        except ValueError:
            raise Http404() from None
        current = get_object_or_404(plans, pk=plan_id)
    else:
        current = None if request.GET.get("new") == "1" else plans.first()
    readonly = bool(current and not current.source_enabled)
    documents_first = not (tracker and tracker.enabled)
    latest = current.tracker_drafts.only("pk").order_by("-created_at", "-pk").first() if current and not readonly else None
    source = TrackerReportSource(current) if current else None
    state = report_controls.state(source, request.user) if current else {}
    from .digest_library_views import _plans
    feed_plans = (FeedReportPlan.objects.filter(created_by=request.user, feed__created_by=request.user,
                  feed__kb=kb, writes_tracker=False).select_related("feed").order_by("-updated_at"))
    outputs = (_plans(request.user).filter(Q(tracker__kb=kb) | Q(source_links__left=kb) |
                                           Q(source_links__right=kb)).distinct())
    response = chat_automation.render_builder(request, "kb/connector.html", {
        "can_manage": True,
        "feed_plans": report_controls.with_last_result(feed_plans),
        "output_plans": report_controls.with_last_result(outputs), "teams_choices": choices_for(request.user),
        "email_choice": email_choice_for(request.user),
        "can_cross_analyze": access.accessible_kbs(request.user).order_by().values("pk")[1:2].exists(),
        "delivery_kb": kb, "delivery_readonly": readonly, "documents_first": documents_first, "tracker_plans": plans, "tracker_plan": current, "can_choose_digest": True,
        "tracker_plan_id": current.pk if current else uuid.uuid4(),
        "tracker_thread": latest,
        "tracker_state": state, "tracker_overview": _overview(source, state) if current else {},
        "tracker_runs": _run_page(source) if current else {"items": [], "next": None},
    })
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
def delete(request, slug, plan_id):
    result = _change(request, slug, plan_id, {"action":"delete"})
    messages.success(request, result["message"])
    return redirect("kb:tracker_delivery", slug=slug)


@transaction.atomic
def _change(request, slug, plan_id, data):
    kb = get_object_or_404(KnowledgeBase.objects.select_for_update(), slug=slug)
    if not access.can_manage_kb(request.user, kb):
        raise Http404()
    action = data.get("action", "start")
    if action == "delete":
        plan = get_object_or_404(FeedReportPlan.objects.select_for_update(), pk=plan_id, writes_tracker=False,
                                 tracker__kb=kb, created_by=request.user)
        report_controls.delete_plan(plan)
        return {"ok":True, "message":"投递计划已删除。"}
    if action not in ("settings", "start", "pause", "resume", "update_delivery"):
        raise ValueError("不支持的投递操作。")
    tracker, _ = KbTracker.objects.select_for_update().get_or_create(kb=kb)
    plan = FeedReportPlan.objects.select_for_update().filter(pk=plan_id).first()
    if plan is None:
        if data.get("existing_plan") or action not in ("settings", "start"):
            raise Http404()
        plan = FeedReportPlan.objects.create(pk=plan_id, tracker=tracker, created_by=request.user,
                                             document_based=not tracker.enabled)
    elif plan.writes_tracker or plan.tracker_id != tracker.pk or plan.created_by_id != request.user.pk:
        raise Http404()
    source = TrackerReportSource(plan)
    if not plan.source_enabled:
        raise ValueError("追踪表已关闭，启用后才能修改投递计划。")
    if action in ("pause", "resume", "update_delivery"):
        return report_controls.change(request.user, source, data)
    feed_reports.remember_request_site(request.user, source, request)
    if action == "settings":
        feed_reports.save_workflow_settings(request.user, source, data)
        return {"ok": True, "report": report_controls.state(source, request.user)}
    # 网络重试与两个浏览器标签都应接续原会话。
    job = plan.tracker_drafts.order_by("-created_at", "-pk").first()
    if job is not None:
        return {"ok": True, "job": _json(job), "resume": True}
    chat = data.get("via_chat") is True
    card = chat_automation.lock_action(request.user, data) if chat else None
    job = collector_api.create_draft(user=request.user, kb=tracker.kb, tracker_plan=plan,
                                     created_via="chat" if chat else "web",
                                     requirement=data.get("prompt", ""), allow_private=False,
                                     conversation=True, response_language=_response_language(request),
                                     digest_requested=data.get("digest_requested"))
    chat_automation.bind(card, job)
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
