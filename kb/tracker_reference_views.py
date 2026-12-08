"""Searchable selectors for reusable record-registration references. Never return document bodies."""
import json
from uuid import UUID

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import access
from .models import Document, KbTracker, KnowledgeBase
from .tracker_reference_config import STALE, compatible, normalize, save, source_libraries
from .tracker_sheets import permitted_docs


def selection(tracker, user):
    config = normalize(tracker.reference_config)
    docs = permitted_docs(Document.objects.filter(access.kb_q(user, "kb__"), pk__in=config.get("documents", []))).select_related("kb__parent").defer("md_content", "html_content")
    tables = access.accessible_kbs(user).filter(pk__in=config.get("trackers", []))
    names = {str(doc.pk): doc.original_name for doc in docs if compatible(user, tracker.kb, doc.kb)}
    names.update({str(lib.pk):lib.name for lib in tables if compatible(user, tracker.kb, lib)})
    return {"config":config, "names":names, "version":tracker.reference_version}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def reference_options(request):
    user = request.user
    if not access.can_use_kbs(user):
        raise Http404
    target = None
    if slug := request.GET.get("target"):
        target = get_object_or_404(KnowledgeBase.objects.filter(access.managed_q(user)), slug=slug)
    try:
        if request.method == "POST" or request.GET.get("action") == "settings":
            if not target:
                raise Http404
            tracker = get_object_or_404(KbTracker, kb=target)
            if request.method == "POST":
                data = json.loads(request.body)
                if not isinstance(data, dict) or type(data.get("version")) is not int:
                    raise ValueError("请重新打开登记参考设置。")
                tracker = save(tracker, user, data.get("config"), version=data["version"])
            return JsonResponse(selection(tracker, user))
        roots = access.accessible_kbs(user).order_by("name", "pk")
        if target:
            roots = roots.exclude(pk=access.root_kb(target).pk)
        term = request.GET.get("q", "")[:160].strip()
        library = request.GET.get("library")
        if library:
            lib = get_object_or_404(roots, pk=UUID(library))
            if target and not compatible(user, target, lib):
                raise Http404
            scope = (source_libraries(user, target, lib) if target else KnowledgeBase.objects.filter(
                access.kb_q(user)).filter(Q(pk=lib.pk)|Q(parent=lib)))
            items = permitted_docs(Document.objects.filter(kb__in=scope, original_name__icontains=term)).order_by("original_name","pk")
            page = Paginator(items.values("pk", "original_name"), 24).get_page(request.GET.get("page"))
            return JsonResponse({"items":[{"id":str(d["pk"]), "name":d["original_name"]} for d in page],
                                 "next":page.next_page_number() if page.has_next() else None,
                                 "has_tracker":KbTracker.objects.filter(kb=lib, enabled=True).exists()})
        page = Paginator(roots.filter(name__icontains=term).prefetch_related("shared_departments"), 24).get_page(request.GET.get("page"))
        return JsonResponse({"items":[{"id":str(lib.pk), "name":lib.name} for lib in page
                                       if not target or compatible(user,target,lib)],
                             "next":page.next_page_number() if page.has_next() else None})
    except (TypeError, ValueError) as exc:
        return JsonResponse({"error":str(exc)[:300]}, status=409 if str(exc) == STALE else 400)
