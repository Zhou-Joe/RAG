"""生产数据恢复：把备份 zip 换入 /data（仅 staff）。

备份太大（~1.5GB）进不了 git，也超出镜像体积预算；走浏览器上传。
布局与 MANIFEST 约定一致：
  db 包:   <snapshot>/db/db.sqlite3 + db/keyword.db + data/{chroma,doc_images,doc_meta,secrets}
  media 包: <snapshot>/media/...
secrets/feed-credentials.key 是数据源凭据与报告工作流地址的加密密钥：不随库一起
换过来，恢复过去的凭据在本地解不开（数据源页报「无法解密」）。

db 包只带 db.sqlite3 也可以：keyword.db 和 data/ 下各项，包里没有的保留现有的
（同一份库的较新快照适用；索引缺失的文档重新入库即可）。库已经迁好、只补密钥时，
包里放 data/secrets/feed-credentials.key 一项即可，数据库和 old_db 里的备份都不动。

应用在后台线程解压换入，完成后 os._exit(3) 让 Docker（restart:
unless-stopped）带新数据重启；启动时 migrate + ensure_admin 照常执行。
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.shortcuts import render

logger = logging.getLogger(__name__)

_MAX_UPLOAD_BYTES = 3 * 1024 * 1024 * 1024  # 单包上限 3GB
_DATA_SUBDIRS = ("chroma", "doc_images", "doc_meta", "secrets")
_KEY_ENTRY = "data/secrets/feed-credentials.key"
_PHASE = {"phase": "idle", "detail": ""}


def _restore_root() -> Path:
    d = Path(settings.DATA_ROOT) / "restore"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_members(zf: zipfile.ZipFile) -> list[str]:
    """拒绝路径穿越（zip-slip）。"""
    out = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        parts = Path(info.filename).parts
        if ".." in parts or ":" in info.filename or info.filename.startswith(("/", "\\")):
            raise RuntimeError(f"可疑路径: {info.filename}")
        out.append(info.filename)
    return out


def _find_root(zf: zipfile.ZipFile, marker: str) -> str:
    """定位包含 marker（如 'db/db.sqlite3'）的条目，返回其前缀目录。"""
    for name in zf.namelist():
        if name == marker or name.endswith("/" + marker):
            return name[: -(len(marker) + 1)] if name != marker else ""
    raise RuntimeError(f"备份包里找不到 {marker}")


def _extract_subset(zf: zipfile.ZipFile, prefix: str, members: list[str],
                    dest: Path, wanted: list[str]) -> None:
    """把 prefix 下 wanted 子路径解到 dest/<子路径>。"""
    keep = tuple(f"{prefix}/{w}/" if prefix else f"{w}/" for w in wanted)
    for name in members:
        if not any(name.startswith(k) for k in keep):
            continue
        rel = name[len(prefix) + 1:] if prefix else name
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(name) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)


def _apply_db_zip(zip_path: Path) -> None:
    data_root = Path(settings.DATA_ROOT)
    data_dir = Path(settings.DATA_DIR)
    stage = _restore_root() / "stage_db"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path) as zf:
        members = _safe_members(zf)
        # 只带密钥的包（data/secrets/feed-credentials.key）也收：库已迁好、密钥后到的情况
        root = _find_root(zf, "db/db.sqlite3") if any(m.endswith("db/db.sqlite3") for m in members) else None
        if root is None:
            if _KEY_ENTRY not in members:
                raise RuntimeError("备份包里找不到 db/db.sqlite3")
        else:
            with zf.open(f"{root}/db/db.sqlite3" if root else "db/db.sqlite3") as src, \
                    open(stage / "db.sqlite3", "wb") as dst:
                shutil.copyfileobj(src, dst, 1024 * 1024)
            kw_entry = f"{root}/db/keyword.db" if root else "db/keyword.db"
            if kw_entry in members:  # 只带数据库的包：没有 keyword.db 时保留现有索引
                with zf.open(kw_entry) as src, open(stage / "keyword.db", "wb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
        # data/ 子目录（chroma、doc_images、doc_meta、secrets）位于 <root>/data/ 下
        _extract_subset(zf, f"{root}/data" if root else "data", members,
                        stage / "data", _DATA_SUBDIRS)
    secrets = stage / "data" / "secrets"
    if secrets.is_dir():  # 与 feed_credentials._cipher 新建时的权限一致
        secrets.chmod(0o700)
        for key in secrets.iterdir():
            if key.is_file():
                key.chmod(0o600)
    # 不在活进程里换库（Windows 下 SQLite 文件被本进程占用，rename 会失败；
    # Linux 虽允许但同样不优雅）——写 PENDING 标记，重启后由
    # finalize_restore 在任何数据库连接建立之前完成换入。
    (_restore_root() / "PENDING_db").write_text("stage_db", encoding="utf-8")


def _swap_db_stage() -> None:
    """把 stage_db 换入正式位置（仅由 finalize_restore 在启动期调用）。"""
    data_root = Path(settings.DATA_ROOT)
    data_dir = Path(settings.DATA_DIR)
    stage = _restore_root() / "stage_db"
    if not stage.is_dir():
        raise RuntimeError("数据库恢复暂存目录不存在")
    data_dir.mkdir(parents=True, exist_ok=True)
    bak = _restore_root() / "old_db"
    started = stage / ".swapping"
    main = stage / "db.sqlite3"
    keyword = stage / "keyword.db"
    parts = [sub for sub in _DATA_SUBDIRS if (stage / "data" / sub).is_dir()]
    if not started.exists():
        if not (main.is_file() or keyword.is_file() or parts):
            raise RuntimeError("数据库恢复暂存目录为空")
        if main.is_file() and bak.exists():
            shutil.rmtree(bak)
        bak.mkdir(parents=True, exist_ok=True)
        # A key-only restore keeps the previous database backup. Clear just the
        # slots we are about to use, before moving anything out of live storage.
        for name in parts:
            previous = bak / name
            if previous.is_dir():
                shutil.rmtree(previous)
            elif previous.exists():
                previous.unlink()
        started.touch()

    def install(staged, target):
        if not staged.exists():
            return  # This entry was already moved on a previous startup.
        previous = bak / target.name
        if target.exists():
            target.rename(previous)
        staged.rename(target)

    for staged, target in ((main, data_root / "db.sqlite3"), (keyword, data_dir / "keyword.db")):
        if staged.is_file():
            for suffix in ("-wal", "-shm"):
                sidecar = target.with_name(target.name + suffix)
                if sidecar.exists():
                    sidecar.rename(bak / sidecar.name)
            install(staged, target)
    for name in parts:
        install(stage / "data" / name, data_dir / name)


def _apply_media_zip(zip_path: Path) -> None:
    media_root = Path(settings.MEDIA_ROOT)
    stage = _restore_root() / "stage_media"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path) as zf:
        members = _safe_members(zf)
        # media zip 可能没有显式目录条目：按路径段里的 media/ 定位根
        root = None
        for name in members:
            parts = Path(name).parts
            if "media" in parts:
                root = "/".join(parts[: parts.index("media")])
                break
        if root is None:
            raise RuntimeError("备份包里找不到 media/ 目录")
        _extract_subset(zf, root, members, stage, ["media"])
    (_restore_root() / "PENDING_media").write_text("stage_media", encoding="utf-8")


def _swap_media_stage() -> None:
    """把 stage_media 合并进 MEDIA_ROOT（仅由 finalize_restore 启动期调用）。"""
    media_root = Path(settings.MEDIA_ROOT)
    src_root = _restore_root() / "stage_media" / "media"
    media_root.mkdir(parents=True, exist_ok=True)
    for item in src_root.iterdir():
        target = media_root / item.name
        if target.exists():
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
        shutil.move(str(item), str(target))


def _run_apply(kind: str) -> None:
    try:
        _PHASE.update(phase="applying", detail=kind)
        # 释放本进程持有的 SQLite 连接：换库要对 db.sqlite3 做 rename，
        # Windows 不允许重命名被占用的文件（Linux 无此限制，双保险）
        try:
            from django.db import connections
            connections.close_all()
        except Exception:
            pass
        zip_path = _restore_root() / "uploads" / (f"{kind}.zip")
        if not zip_path.exists():
            _PHASE.update(phase="error", detail=f"未找到上传包 {kind}.zip")
            return
        if kind == "db":
            _apply_db_zip(zip_path)
        else:
            _apply_media_zip(zip_path)
        _PHASE.update(phase="done", detail=kind)
        logger.warning("restore(%s) 完成，退出让容器带新数据重启", kind)
    except Exception:
        logger.exception("restore(%s) 失败", kind)
        _PHASE.update(phase="error", detail=kind)
        return
    from fos_rag import service_history
    service_history.mark(ending="restore")
    os._exit(3)  # restart: unless-stopped → 自动重启


@staff_member_required
def restore_view(request):
    action = request.GET.get("action", "")
    if action == "status":
        root = _restore_root()
        for flag in ("PENDING_db", "PENDING_media"):
            failed = root / f"{flag}.failed"
            pending = root / flag
            if failed.exists():
                return JsonResponse({"phase": "error",
                                     "detail": f"{flag} 启动期换入失败（见容器日志）"})
            if pending.exists():
                return JsonResponse({"phase": "pending-restart",
                                     "detail": flag})
        return JsonResponse(_PHASE)
    if request.method == "POST":
        if action == "chunk":
            # 分片上传：大包（GB 级）走整块 multipart 会把 ASGI worker 压死
            # （Django ASGI 全量缓冲请求体）；客户端切 20MB 片逐个追加。
            kind = request.POST.get("kind", "")
            if kind not in ("db", "media"):
                return JsonResponse({"ok": False, "error": "kind 不合法"}, status=400)
            index = request.POST.get("index", "")
            if not index.isdigit():
                return JsonResponse({"ok": False, "error": "index 不合法"}, status=400)
            f = request.FILES.get("blob")
            if not f:
                return JsonResponse({"ok": False, "error": "没有分片"}, status=400)
            if f.size > 64 * 1024 * 1024:
                return JsonResponse({"ok": False, "error": "单片超过 64MB"}, status=400)
            updir = _restore_root() / "uploads"
            updir.mkdir(parents=True, exist_ok=True)
            part = updir / f"{kind}.zip.part"
            if index == "0" and request.POST.get("reset") == "1":
                part.unlink(missing_ok=True)
            expected = int(index) * 64 * 1024 * 1024  # 粗校验：分片应按顺序追加
            if part.exists() and part.stat().st_size > expected + 64 * 1024 * 1024:
                return JsonResponse({"ok": False, "error": "分片乱序，请从头重传"}, status=409)
            with open(part, "ab") as dst:
                for chunk in f.chunks(1024 * 1024):
                    dst.write(chunk)
            return JsonResponse({"ok": True, "index": int(index),
                                 "size": part.stat().st_size})
        if action == "commit":
            kind = request.POST.get("kind", "")
            if kind not in ("db", "media"):
                return JsonResponse({"ok": False, "error": "kind 不合法"}, status=400)
            updir = _restore_root() / "uploads"
            part, target = updir / f"{kind}.zip.part", updir / f"{kind}.zip"
            if not part.exists():
                return JsonResponse({"ok": False, "error": "没有已上传的分片"}, status=400)
            if part.stat().st_size > _MAX_UPLOAD_BYTES:
                part.unlink(missing_ok=True)
                return JsonResponse({"ok": False, "error": "文件超过 3GB 上限"}, status=400)
            part.rename(target)
            return JsonResponse({"ok": True, "saved": target.name,
                                 "size": target.stat().st_size})
        if action == "upload":
            f = request.FILES.get("file")
            if not f:
                return JsonResponse({"ok": False, "error": "没有文件"}, status=400)
            kind = request.POST.get("kind", "")
            if kind not in ("db", "media"):
                return JsonResponse({"ok": False, "error": "kind 不合法"}, status=400)
            if f.size > _MAX_UPLOAD_BYTES:
                return JsonResponse({"ok": False, "error": "文件超过 3GB 上限"}, status=400)
            updir = _restore_root() / "uploads"
            updir.mkdir(parents=True, exist_ok=True)
            target = updir / f"{kind}.zip"
            with open(target, "wb") as dst:
                for chunk in f.chunks(1024 * 1024):
                    dst.write(chunk)
            return JsonResponse({"ok": True, "saved": target.name, "size": f.size})
        if action == "apply":
            if _PHASE.get("phase") == "applying":
                return JsonResponse({"ok": False, "error": "已有恢复在进行"}, status=409)
            kind = request.POST.get("kind", "")
            if kind not in ("db", "media"):
                return JsonResponse({"ok": False, "error": "kind 不合法"}, status=400)
            threading.Thread(target=_run_apply, args=(kind,), daemon=True).start()
            return JsonResponse({"ok": True, "started": kind})
        if action == "cleanup":
            # 清空恢复工作区（上传包/旧数据留档/暂存）。要求没有进行中的恢复。
            if _PHASE.get("phase") == "applying":
                return JsonResponse({"ok": False, "error": "恢复进行中，禁止清理"}, status=409)
            for flag in ("PENDING_db", "PENDING_media"):
                if (_restore_root() / flag).exists():
                    return JsonResponse({"ok": False, "error": "有待换入的 PENDING 标记，禁止清理"}, status=409)
            root = _restore_root()
            freed = 0
            for sub in ("uploads", "old_db", "stage_db", "stage_media"):
                p = root / sub
                if p.exists():
                    freed += sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
                    shutil.rmtree(p, ignore_errors=True)
            return JsonResponse({"ok": True, "freed_mb": round(freed / 1048576)})
    return render(request, "kb/restore.html")
