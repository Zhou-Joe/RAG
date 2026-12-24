from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from . import access, sharepoint_sync
from .models import Document, PersonalEntraConnection, SharePointSource
from .sharepoint_client import SHARE, FolderClient, FolderError, check_config, folder_head, pack, unpack, selected, selection
from .sharepoint_entra import connection_from_form, runtime_config

# What a round in progress is closed with when the owner pauses the library.
STOPPED = "已暂停定时同步，本轮已停止。"


def _source(user, slug):
    source = get_object_or_404(SharePointSource.objects.select_related("kb__created_by"), kb__slug=slug)
    if not sharepoint_sync.can_configure(user, source.kb):
        raise Http404
    return source


@transaction.atomic
def configure(kb, post, user, source=None):
    fields, stored, config = connection_from_form(post, user, source, saving=True)
    enabled = post.get("sp_start") == "on"
    if enabled:
        check_config(config, fields["auth_mode"])
    if source is None and stored.get("outlook", {}).get("grouping") in ("thread", "message"):
        from .models import KbTracker
        KbTracker.objects.get_or_create(kb=kb, defaults={"enabled": True})
    source = source or SharePointSource(kb=kb)
    for key, value in fields.items():
        setattr(source, key, value)
    source.connection = pack(stored)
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
@sensitive_post_parameters("sp_secret", "sp_token", "sp_share_password", "sp_list_url", "sp_content_url", "ol_sender", "ol_subject")
def preview(request, slug=None):
    if not access.can_use_kbs(request.user):
        raise Http404
    source = _source(request.user, slug) if slug is not None else None
    if source and source.provider == "local":
        raise Http404
    try:
        fields, _, config = connection_from_form(request.POST, request.user, source)
        if fields["provider"] == "outlook":
            from .outlook_client import OutlookClient
            return JsonResponse(OutlookClient(config, fields["auth_mode"]).preview(timezone.now()))
        if fields["provider"] == SHARE:
            from .share_client import ShareClient
            client = ShareClient(config)
            try:
                result = _folder_preview(client, fields)
            finally:
                client.close()
        else:
            result = _folder_preview(FolderClient(config, fields["auth_mode"]), fields)
        return JsonResponse(result, status=200 if result["ok"] else 400)
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)


def _folder_preview(client, fields):
    """Read the listing and one file: counts and the first names, never the connection details."""
    files = client.listing(fields["provider"], fields["folder"])
    only = selection(client.config)
    present = {file.name.casefold() for file in files.values()} | {file.path.casefold() for file in files.values()}
    missing = [name for name in client.config.get("only") or [] if name.casefold() not in present]
    files = {key: file for key, file in files.items() if selected(file, only)}
    note = client.notice()
    if missing:
        note = f"清单里找不到 {len(missing)} 个指定的文件：" + "、".join(missing[:3]) + ("…" if len(missing) > 3 else "") + note
    sample = next((file for file in files.values() if file.supported), None)
    result = {"listed": len(files), "sample": sample.name if sample else "", "missing": len(missing)}
    # Which files come first and where they sit. Nobody can pick file names or a path from a
    # listing they never see; the first names are in listing order, the order a limited run reads.
    wanted = [file for file in files.values() if file.supported]
    result["first"] = [file.path or file.name for file in wanted[:6]]
    heads = {}
    for file in wanted:
        head = folder_head(file)
        heads[head] = heads.get(head, 0) + 1
    result["folders"] = sorted(heads.items(), key=lambda item: -item[1])[:8]
    if sample:
        try:
            client.content(sample)
        except FolderError as exc:
            return {**result, "ok": False, "message": str(exc) + note}
    return {**result, "ok": True, "message": ("已验证文件内容。" if sample else "目录可读，暂无可供验证的支持格式文件。") + note}


def _failed_mail(source):
    from django.db.models import Exists, OuterRef
    from .document_controls import retryable_revisions
    return Document.objects.filter(Exists(retryable_revisions(source.kb, OuterRef("pk"))),
                                   status=Document.Status.FAILED)


def mailbox_retry_count(user, kb, entries):
    """None means there is no mailbox action here, zero keeps it available for live updates."""
    if not sharepoint_sync.can_configure(user, kb):
        return None
    source = getattr(kb, "sharepoint_source", None)
    if source is None or source.provider != "outlook":
        return None
    return _failed_mail(source).count() if any(entry.failed for entry in entries.values()) else 0


def _retry_mail_index(source):
    from .pipeline import process_document_async
    failed = _failed_mail(source)
    ids = list(failed.select_for_update().values_list("pk", flat=True))
    if not ids:
        raise FolderError("没有需要重试的邮件文档。")
    for start in range(0, len(ids), 500):
        failed.filter(pk__in=ids[start:start + 500]).update(
            status=Document.Status.PENDING, error_msg="", stage_detail="等待重试", updated_at=timezone.now())
    for pk in ids:
        transaction.on_commit(lambda pk=pk: process_document_async(pk), robust=True)


def _context(source):
    rows = source.runs.all()[:30]
    return {"source": source, "kb": source.kb, "runs": rows,
            "failed_mail": _failed_mail(source).count() if source.provider == "outlook" else 0,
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
@sensitive_post_parameters("sp_secret", "sp_token", "sp_share_password", "sp_list_url", "sp_content_url", "ol_sender", "ol_subject")
def settings(request, slug):
    source = _source(request.user, slug)
    if request.method == "POST":
        action = request.POST.get("action")
        is_ajax = request.headers.get("x-requested-with") == "XMLHttpRequest"
        try:
            with transaction.atomic():
                now = timezone.now()
                retrying = action == "retry_mail_index" and source.provider == "outlook"
                stopped = False
                # Pausing also ends a round in progress. Every other change waits for it to finish.
                if not retrying and action != "pause" and (action != "restore_file" or source.provider == "outlook"):
                    if not SharePointSource.objects.filter(sharepoint_sync.available(now), pk=source.pk).update(lease=None, lease_until=None):
                        raise FolderError("正在同步，请在本轮结束后修改。")
                    source.refresh_from_db()
                    source.runs.filter(status="running").update(status="failed", finished_at=now,
                                                               error="上次同步中断。")
                if retrying:
                    _retry_mail_index(source)
                elif action == "save":
                    if source.provider == "local":
                        from .local_folders import configure as configure_local
                        configure_local(source, request.POST)
                    else:
                        configure(source.kb, request.POST, request.user, source)
                elif action == "pause":
                    source.enabled, source.next_run_at, source.requested = False, None, ""
                    fields = ["enabled", "next_run_at", "requested"]
                    if source.lease:
                        # A round in progress gives up at its next checkpoint, after the file it is reading.
                        stopped = bool(source.lease_until and source.lease_until > now)
                        source.lease = source.lease_until = None
                        source.runs.filter(status="running").update(status="failed", finished_at=now,
                                                                     error=STOPPED if stopped else "上次同步中断。")
                        fields += ["lease", "lease_until"]
                    source.save(update_fields=fields)
                elif action in ("sync", "resume"):
                    if source.provider != "local":
                        check_config(runtime_config(source), source.auth_mode)
                    if action == "resume":
                        source.enabled = True
                    source.next_run_at, source.requested = now, "manual"
                    source.save(update_fields=["enabled", "next_run_at", "requested"])
                    if source.provider != "local":
                        transaction.on_commit(lambda: sharepoint_sync.wake(source.pk), robust=True)
                elif action == "restore_file":
                    key = request.POST.get("remote_id", "")
                    if not source.files.filter(remote_id=key).exclude(excluded_name="").update(excluded_name=""):
                        raise FolderError("找不到已排除的文件。")
                    if source.provider == "outlook":
                        # The deleted mail may precede the last successful incremental scan.
                        stored = unpack(source)
                        stored.pop("outlook_since", None)
                        source.connection = pack(stored)
                        source.save(update_fields=["connection"])
                else:
                    raise FolderError("未知操作。")
            notice = {"retry_mail_index": "已将失败的邮件文档重新加入本地处理队列。",
                      "save": "连接配置已保存。", "pause": STOPPED if stopped else "已暂停定时同步。",
                      "sync": "同步已排队。", "resume": "已恢复定时同步。",
                      "restore_file": "文件将在下次同步时重新入库。"}[action]
        except ValueError as exc:
            if is_ajax:
                return JsonResponse({"ok": False, "message": str(exc)}, status=400)
            messages.error(request, str(exc))
            return redirect("kb:sharepoint_settings", slug=slug)
        if is_ajax and action != "save":
            activity_html = render_to_string("kb/_sharepoint_activity.html", _context(_source(request.user, slug)),
                                             request=request)
            return JsonResponse({"ok": True, "message": notice, "activity_html": activity_html})
        messages.success(request, notice)
        if is_ajax:
            return JsonResponse({"ok": True})
        return redirect("kb:sharepoint_settings", slug=slug)
    context = _context(source)
    context["personal_entra"] = PersonalEntraConnection.objects.filter(user=request.user).exists()
    context["excluded_files"] = source.files.exclude(excluded_name="").order_by("excluded_name", "pk").values("remote_id", "excluded_name")
    try:
        config = unpack(source)
        context.update(outlook=config.get("outlook", {}), layout=config.get("layout", "single"), tenant=config.get("tenant_id", ""),
                       app_id=config.get("client_id", ""), has_list=bool(config.get("list_url")),
                       has_content=bool(config.get("content_url")), has_secret=bool(config.get("secret")),
                       only="\n".join(config.get("only") or []), cap=config.get("cap") or "",
                       share_path=config.get("path", ""), share_user=config.get("username", ""),
                       has_share_secret=bool(config.get("secret")))
    except FolderError as exc:
        messages.error(request, str(exc))
    return render(request, "kb/sharepoint_settings.html", context)
