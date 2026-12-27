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
from .spreadsheet_rows import SPREADSHEET_TYPES
from .tracker_reference_config import MAX_SOURCES, STALE, compatible, normalize, save, source_libraries
from .tracker_sheets import permitted_docs


def selection(tracker, user):
    from .active_fields import extraction_fields
    config = normalize(tracker.reference_config)
    docs = permitted_docs(Document.objects.filter(access.kb_q(user, "kb__"), pk__in=config.get("documents", []))).select_related("kb__parent").defer("md_content", "html_content")
    docs = docs.annotate(has_body=~Q(md_content=""))
    roots = access.accessible_kbs(user).filter(pk__in=[*config.get("trackers",[]),*config.get("libraries",[])])
    detail = {}
    for doc in docs:
        if compatible(user,tracker.kb,doc.kb):
            root = access.root_kb(doc.kb)
            detail[f"document:{doc.pk}"] = {"name":doc.original_name, "library":root.name, "library_id":str(root.pk),
                                             "spreadsheet":doc.is_spreadsheet, "direct_allowed":not doc.is_spreadsheet and doc.has_body}
    enabled = set(str(k) for k in KbTracker.objects.filter(kb__in=roots,enabled=True).values_list("kb_id",flat=True))
    for lib in roots:
        if not compatible(user,tracker.kb,lib): continue
        pk = str(lib.pk)
        source = {"name": lib.name, "library": lib.name, "library_id": pk}
        if pk in config.get("libraries",[]): detail[f"library:{pk}"] = source
        if pk in config.get("trackers",[]) and pk in enabled: detail[f"tracker:{pk}"] = source
    visible = set(extraction_fields(tracker.kb, tracker))
    pdf_fields = [f["label"] for f in tracker.fields if f["label"] in visible and f.get("type") != "subtable"]
    return {"config":config,"sources":detail,"names":{k.split(":",1)[1]:v["name"] for k,v in detail.items()},
            "pdf_field_choices":pdf_fields,
            "limits":limits(),"version":tracker.reference_version}


def limits():
    return {"sources":MAX_SOURCES}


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
                tracker = save(tracker, user, data.get("config"), version=data["version"], require_fields=True)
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
            page = Paginator(items.annotate(has_body=~Q(md_content="")).values("pk","original_name","file_type","has_body"), 24).get_page(request.GET.get("page"))
            return JsonResponse({"items":[{"id":str(d["pk"]), "name":d["original_name"],
                                           "spreadsheet":d["file_type"] in SPREADSHEET_TYPES,
                                           "direct_allowed":d["file_type"] not in SPREADSHEET_TYPES and d["has_body"]} for d in page],
                                 "next":page.next_page_number() if page.has_next() else None,
                                 "limits":limits(),"has_tracker":KbTracker.objects.filter(kb=lib, enabled=True).exists()})
        page = Paginator(roots.filter(name__icontains=term).prefetch_related("shared_departments"), 24).get_page(request.GET.get("page"))
        return JsonResponse({"limits":limits(),"items":[{"id":str(lib.pk), "name":lib.name} for lib in page
                                       if not target or compatible(user,target,lib)],
                             "next":page.next_page_number() if page.has_next() else None})
    except (TypeError, ValueError) as exc:
        return JsonResponse({"error":str(exc)[:300]}, status=409 if str(exc) == STALE else 400)
