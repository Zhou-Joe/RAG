"""Read-only browser directory monitors. No server filesystem paths are accepted."""
import json
import uuid
from datetime import timedelta

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from . import sharepoint_sync as folders
from .models import SharePointSource
from .sharepoint_client import FolderError, RemoteFile, _hash, _usable, pack, unpack


def _uuid(value):
    try:
        return uuid.UUID(value or "")
    except ValueError:
        raise FolderError("请重新连接本机文件夹。") from None


def _valid_name(name):
    return (0 < len(name) <= 255 and not name.startswith((".", "~$"))
            and not any(c in "/\\:" or ord(c) < 32 for c in name))


def configure(source, post):
    minutes = post.get("sp_interval", "5")
    if minutes not in ("1", "5", "15", "30", "60", "360", "1440"):
        raise FolderError("请选择有效的同步频率。")
    source.interval_minutes = int(minutes)
    source.enabled = post.get("sp_start") == "on"
    source.next_run_at = timezone.now() if source.enabled else None
    source.requested = ("manual" if source.pk else "initial") if source.enabled else ""
    source.save()


def create(kb, post):
    name = post.get("local_folder", "")
    if not _valid_name(name):
        raise FolderError("请选择本机文件夹。")
    source = SharePointSource(kb=kb, provider="local", auth_mode="browser", folder=name,
                              connection=pack({"binding": str(_uuid(post.get("local_binding")))}))
    configure(source, post)
    return source


def _entry(data):
    if not isinstance(data, dict):
        raise FolderError("文件清单格式有误。")
    path, size, modified = data.get("path"), data.get("size"), data.get("modified")
    if (not isinstance(path, str) or len(path) > 4096 or not all(map(_valid_name, path.split("/")))
            or type(size) is not int or not 0 <= size < 2**53
            or type(modified) is not int or abs(modified) >= 2**53):
        raise FolderError("文件清单格式有误。")
    return RemoteFile(_hash("local", path), path, path.split("/")[-1], path, _hash(size, modified), size, None)


def _plan(run, entries):
    # Compare a page of metadata in one query. Never ask the browser to send
    # unchanged bytes, even after a reload or when two tabs are open.
    if not isinstance(entries, list) or not 1 <= len(entries) <= 200:
        raise FolderError("文件清单格式有误。")
    files = [_entry(data) for data in entries]
    existing = {item.remote_id: item for item in run.source.files.select_related("pending")
                .defer("pending__md_content", "pending__html_content")
                .filter(remote_id__in=[file.key for file in files])}
    needed = []
    for index, file in enumerate(files):
        outcome = folders._existing(existing.get(file.key), file.version) if file.supported else "skipped"
        if outcome:
            run.counts[outcome] += 1
        else:
            needed.append(index)
    return needed


class _Upload:
    def __init__(self, upload):
        self.upload = upload

    def content(self, file):
        file.check_size(self.upload.size)
        raw = self.upload.read(file.max_bytes + 1)
        if not _usable(file, "application/octet-stream", raw):
            raise FolderError("文件为空、格式有误或已发生变化。")
        return raw


def _finish(run, interrupted):
    source = run.source
    now = timezone.now()
    error = ("本轮扫描中断，已保留同步进度。" if interrupted else
             run.error or ("部分文件未能同步，下次扫描会重试。" if run.counts["failed"] else ""))
    next_run = now + timedelta(minutes=source.interval_minutes) if source.enabled else None
    if interrupted and source.enabled:
        next_run = now
    source.runs.filter(pk=run.pk).update(finished_at=now, status="failed" if error else "done",
                                         counts=run.counts, error=error)
    SharePointSource.objects.filter(pk=source.pk, lease=run.pk).update(
        requested="", lease=None, lease_until=None, next_run_at=next_run)


@transaction.atomic
def _progress(source, post, upload):
    token = _uuid(post.get("run"))
    run = get_object_or_404(source.runs, pk=token, status="running")
    folders._fence(run)
    run.refresh_from_db()
    action = post.get("action")
    result = {}
    if action == "plan":
        result["needed"] = _plan(run, json.loads(post.get("files", "")))
    elif action == "upload":
        file = _entry(json.loads(post.get("entry", "")))
        if not file.supported or not upload or file.name != upload.name or file.size != upload.size:
            raise FolderError("文件与清单不匹配。")
        try:
            outcome = folders._stage(run, _Upload(upload), file, has_pending=True)
        except folders.RoundStopped:
            raise
        except FolderError as exc:
            run.error = run.error or f"{file.name} · {exc}"
            outcome = "failed"
        run.counts[outcome] += 1
        result["outcome"] = outcome
    elif action in ("finish", "interrupt"):
        for key in ("failed", "skipped"):
            value = int(post.get(key, "0"))
            if not 0 <= value <= 2**31:
                raise FolderError("文件清单格式有误。")
            run.counts[key] += value
        _finish(run, action == "interrupt")
        return {"counts": run.counts}
    else:
        raise FolderError("未知操作。")
    run.save(update_fields=["counts", "error"])
    return result


@login_required
@require_POST
@never_cache
@sensitive_post_parameters("binding", "files", "entry")
def sync(request):
    post = request.POST
    key = post.get("source", "")
    if post.get("account", str(request.user.pk)) != str(request.user.pk):
        return JsonResponse({"ok": False, "message": "登录账号已更改。"}, status=403)
    if not key.isascii() or not key.isdigit() or len(key) > 18:
        raise Http404
    source = get_object_or_404(SharePointSource.objects.select_related("kb"), pk=key, provider="local")
    if not folders.can_configure(request.user, source.kb):
        raise Http404
    try:
        binding = str(_uuid(post.get("binding")))
        action = post.get("action")
        if action == "connect":
            if post.get("folder") != source.folder:
                raise FolderError("请选择同名文件夹。")
            now = timezone.now()
            changed = SharePointSource.objects.filter(folders.available(now), pk=source.pk,
                connection=source.connection).update(connection=pack({"binding": binding}),
                                                    next_run_at=now if source.enabled else source.next_run_at)
            if not changed:
                raise FolderError("正在同步，请在本轮结束后修改。")
            return JsonResponse({"ok": True})
        if unpack(source).get("binding") != binding:
            return JsonResponse({"ok": False, "disconnected": True}, status=409)
        if action == "begin":
            now = timezone.now()
            if (not source.next_run_at or source.next_run_at > now
                    or (source.lease_until and source.lease_until > now)):
                return JsonResponse({"ok": True, "run": None})
            with transaction.atomic():
                run = folders._claim(source.pk, browser_connection=source.connection)
                if run:
                    run.counts = dict.fromkeys(("created", "updated", "unchanged", "retried", "waiting",
                                                "skipped", "excluded", "failed"), 0)
                    run.save(update_fields=["counts"])
            return JsonResponse({"ok": True, "run": str(run.pk) if run else None})
        return JsonResponse({"ok": True, **_progress(source, post, request.FILES.get("file"))})
    except FolderError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except (ValueError, RecursionError):
        return JsonResponse({"ok": False, "message": "文件清单格式有误。"}, status=400)
