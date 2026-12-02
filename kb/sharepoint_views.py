from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from . import access, sharepoint_sync
from .models import SharePointSource
from .sharepoint_client import FolderClient, FolderError, check_config, form_config, pack, unpack


def _source(user, slug):
    source = get_object_or_404(SharePointSource.objects.select_related("kb__created_by"), kb__slug=slug)
    if not sharepoint_sync.can_configure(user, source.kb):
        raise Http404
    return source


def configure(kb, post, source=None):
    fields, config = form_config(post, source)
    enabled = post.get("sp_start") == "on"
    if enabled:
        check_config(config, fields["auth_mode"])
    source = source or SharePointSource(kb=kb)
    for key, value in fields.items():
        setattr(source, key, value)
    source.connection = pack(config)
    source.enabled = enabled
    source.next_run_at = timezone.now() if enabled else None
    source.requested = ("manual" if source.pk else "initial") if enabled else ""
    source.save()
    if enabled:
        transaction.on_commit(lambda: sharepoint_sync.wake(source.pk), robust=True)
    return source


@login_required
@require_POST
@never_cache
@sensitive_post_parameters("sp_secret", "sp_token", "sp_list_url", "sp_content_url")
def preview(request, slug=None):
    if not access.can_use_kbs(request.user):
        raise Http404
    source = _source(request.user, slug) if slug is not None else None
    try:
        fields, config = form_config(request.POST, source)
        client = FolderClient(config, fields["auth_mode"])
        files = client.listing(fields["provider"], fields["folder"])
        sample = next((file for file in files.values() if file.supported), None)
        result = {"listed": len(files), "sample": sample.name if sample else ""}
        if sample:
            try:
                client.content(sample)
            except FolderError as exc:
                return JsonResponse({**result, "ok": False, "message": str(exc)}, status=400)
        return JsonResponse({**result, "ok": True, "message": "已验证文件内容。" if sample else "目录可读，暂无可供验证的支持格式文件。"})
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)


def _context(source):
    rows = source.runs.all()[:30]
    return {"source": source, "kb": source.kb, "runs": rows,
            "busy": bool(source.lease and source.lease_until and source.lease_until > timezone.now()),
            "queued": bool(source.requested), "file_count": source.files.filter(current__isnull=False).count(),
            "pending_count": source.files.filter(pending__isnull=False).count()}


@login_required
@require_GET
@never_cache
def activity(request, slug):
    return render(request, "kb/_sharepoint_activity.html", _context(_source(request.user, slug)))


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
@sensitive_post_parameters("sp_secret", "sp_token", "sp_list_url", "sp_content_url")
def settings(request, slug):
    source = _source(request.user, slug)
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            with transaction.atomic():
                now = timezone.now()
                if not SharePointSource.objects.filter(sharepoint_sync.available(now), pk=source.pk).update(lease=None, lease_until=None):
                    raise FolderError("正在同步，请在本轮结束后修改。")
                source.refresh_from_db()
                source.runs.filter(status="running").update(status="failed", finished_at=now,
                                                           error="上次同步中断。")
                if action == "save":
                    configure(source.kb, request.POST, source)
                elif action == "pause":
                    source.enabled, source.next_run_at, source.requested = False, None, ""
                    source.save(update_fields=["enabled", "next_run_at", "requested"])
                elif action in ("sync", "resume"):
                    check_config(unpack(source), source.auth_mode)
                    if action == "resume":
                        source.enabled = True
                    source.next_run_at, source.requested = now, "manual"
                    source.save(update_fields=["enabled", "next_run_at", "requested"])
                    transaction.on_commit(lambda: sharepoint_sync.wake(source.pk), robust=True)
                else:
                    raise FolderError("未知操作。")
            messages.success(request, {"save": "连接配置已保存。", "pause": "已暂停定时同步。",
                                       "sync": "同步已排队。", "resume": "已恢复定时同步。"}[action])
        except ValueError as exc:
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"ok": False, "message": str(exc)}, status=400)
            messages.error(request, str(exc))
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"ok": True})
        return redirect("kb:sharepoint_settings", slug=slug)
    context = _context(source)
    try:
        config = unpack(source)
        context.update(layout=config.get("layout", "single"), tenant=config.get("tenant_id", ""),
                       app_id=config.get("client_id", ""), has_list=bool(config.get("list_url")),
                       has_content=bool(config.get("content_url")), has_secret=bool(config.get("secret")))
    except FolderError as exc:
        messages.error(request, str(exc))
    return render(request, "kb/sharepoint_settings.html", context)


@login_required
@require_http_methods(["GET", "POST"])
@never_cache
def guide(request):
    provider = "onedrive" if (request.POST or request.GET).get("provider") == "onedrive" else "sharepoint"
    if request.method == "POST":
        from .sharepoint_package import build_package
        try:
            data = build_package(request.POST)
        except FolderError as exc:
            return render(request, "kb/sharepoint_guide.html",
                          {"error": str(exc), "values": request.POST, "provider": provider}, status=400)
        label = "OneDrive" if provider == "onedrive" else "SharePoint"
        response = HttpResponse(data, content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="EnGenie-{label}-Folder_managed.zip"'
        return response
    return render(request, "kb/sharepoint_guide.html", {"provider": provider})
