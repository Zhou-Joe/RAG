"""The signed-in account's editable Markdown memory."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from kb.personal_memory import MemoryConflict, document_version, edit_entries, list_entries, markdown


def _context(user):
    entries = list_entries(user.pk)
    return {"entries": entries, "version": document_version(entries)}


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def manage(request):
    ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
    if request.method == "GET":
        if ajax:
            return render(request, "accounts/_memory_entries.html", _context(request.user))
        return render(request, "accounts/memory.html", _context(request.user))
    try:
        edit_entries(request.user.pk, request.POST.get("action", ""), request.POST)
    except ValueError as exc:
        status = 409 if isinstance(exc, MemoryConflict) else 400
        if ajax:
            return JsonResponse({"message": str(exc)}, status=status)
        messages.error(request, str(exc))
        return render(request, "accounts/memory.html", _context(request.user), status=status)
    if ajax:
        html = render_to_string("accounts/_memory_entries.html", _context(request.user), request=request)
        return JsonResponse({"html": html})
    return redirect("accounts:memory")


@login_required
@never_cache
@require_GET
def download(request):
    response = HttpResponse(markdown(list_entries(request.user.pk)), content_type="text/markdown; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="agent.md"'
    return response
