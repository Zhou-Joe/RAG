"""Authenticated report inbox shared by the desktop companion and the website."""
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import access
from .models import DesktopReportNotice
from .report_sources import plan_source, scope_accessible


def publish(delivery, spec, source):
    from .feed_reports import report_visible_fields
    # Computations can read a whole record. A later field restriction must also
    # restrict the previously generated workbook, digest, and notification.
    fields = None
    if not delivery.plan.tracker_id:
        referenced = {col.get("field") for col in spec["columns"]}
        referenced.add(spec["range"]["field"])
        referenced.update(item["field"] for item in spec.get("filters", []))
        if None in referenced or "_record" in referenced or "_record_time" in referenced:
            referenced = report_visible_fields(source)
        if referenced is not None:
            fields = sorted(referenced - {"_source_id", "_collected_at", "_record_time", "_record"})
    return DesktopReportNotice.objects.create(
        delivery=delivery, recipient_id=delivery.plan.created_by_id, title=spec["title"],
        conditional=bool(spec.get("trigger")), has_html=bool(delivery.html_content), field_scope=fields)


def notices(user):
    return (DesktopReportNotice.objects.filter(recipient=user, delivery__plan__created_by=user,
                                               delivery__expires_at__gt=timezone.now())
            .select_related("delivery__plan__tracker__kb__parent", "delivery__plan__feed__kb__parent",
                            "delivery__plan__created_by")
            .defer("delivery__content", "delivery__html_content", "delivery__digest", "delivery__plan__destination",
                   "delivery__plan__spec", "delivery__plan__trigger_state", "delivery__plan__feed__header_env",
                   "delivery__plan__feed__adapter_spec"))


def visible(notice, user):
    from .feed_reports import report_visible_fields
    plan = notice.delivery.plan
    source = plan_source(plan)
    if not access.can_edit_feed(user, source):
        return False
    if plan.tracker_id:
        return plan.source_enabled and scope_accessible(source, notice.delivery.tracker_scope, public_viewer=user, download=True)
    fields = report_visible_fields(source)
    return fields is None or (notice.field_scope is not None and set(notice.field_scope) <= fields)


def cursor(request, key):
    try:
        value = int(request.GET.get(key, 0))
        if not 0 <= value < 2**63:
            raise ValueError
        return value
    except (TypeError, ValueError):
        raise Http404() from None


def page_rows(query, user, *, descending):
    batch = list(query.order_by("-pk" if descending else "pk")[:31])
    page = batch[:30]
    rows = [notice for notice in page if visible(notice, user)]
    return rows, page[-1].pk if page else 0, len(batch) > len(page)


@never_cache
@require_GET
def updates(request):
    if not access.can_use_kbs(request.user):
        return JsonResponse({"message": "请先登录 EnGenie。"}, status=401)
    user = str(request.user.pk)
    # Return identity first if this server's cookie switched accounts. A cursor
    # from another user must never skip this user's offline reports.
    if request.GET.get("user") != user:
        return JsonResponse({"user": user, "items": [], "identify": True})
    after = cursor(request, "after")
    rows, last, more = page_rows(notices(request.user).filter(pk__gt=after), request.user, descending=False)
    return JsonResponse({"user": user, "cursor": last or after, "more": more,
                         "items": [{"id": n.pk, "title": n.title} for n in rows]})


@never_cache
@login_required
@require_GET
def inbox(request, notice_id=None):
    query = notices(request.user)
    if notice_id is not None:
        notice = get_object_or_404(query, pk=notice_id)
        if not visible(notice, request.user):
            raise Http404()
        return render(request, "kb/desktop_reports.html", {"selected": notice, "reports": [notice],
                      "digest": (notice.delivery.digest or {}).get("text", "")})
    before = cursor(request, "before")
    rows, last, more = page_rows(query.filter(pk__lt=before) if before else query, request.user, descending=True)
    template = "kb/_desktop_inbox.html" if request.GET.get("history") == "1" else "kb/desktop_reports.html"
    return render(request, template, {"reports": rows, "next": last if more else None})


@never_cache
@login_required
@require_GET
def attachment(request, notice_id, file_format):
    notice = get_object_or_404(notices(request.user), pk=notice_id)
    if file_format not in ("xlsx", "html") or not visible(notice, request.user) or (file_format == "html" and not notice.has_html):
        raise Http404()
    html = file_format == "html"
    content = notice.delivery.html_content if html else notice.delivery.content
    if not content:
        raise Http404()
    response = HttpResponse(bytes(content), content_type="text/html; charset=utf-8" if html else
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    filename = notice.title.replace("/", "-").replace("\\", "-").replace("\r", "").replace("\n", "") or "EnGenie"
    response["Content-Disposition"] = content_disposition_header(True, f"{filename}.{file_format}")
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    return response
