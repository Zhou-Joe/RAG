"""Serve the portable desktop packages published to this EnGenie installation."""
import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.handlers.asgi import ASGIRequest
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe


TARGETS = {
    "win32-x64": "Windows x64",
    "darwin-arm64": "Mac · Apple 芯片",
    "darwin-x64": "Mac · Intel",
    "win32-arm64": "Windows ARM64",
}
ACTIVE_TARGETS = ("win32-x64", "darwin-arm64")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
# A portable package is Electron's runtime plus the app: about 120 MB zipped. Leave room, not rope.
MAX_UPLOAD_BYTES = 600 * 1024 * 1024


def _artifact(path, data):
    return (isinstance(data, dict) and type(data.get("size")) is int and data["size"] > 0
            and re.fullmatch(r"[a-f0-9]{64}", str(data.get("sha256")))
            and not path.is_symlink() and path.is_file() and path.stat().st_size == data["size"])


def _package(directory, target):
    if target not in TARGETS or not VERSION.fullmatch(directory.name) or directory.is_symlink():
        return None
    base = directory / f"EnGenie-{target}"
    archive, manifest = base.with_suffix(".zip"), base.with_suffix(".json")
    try:
        if manifest.is_symlink() or manifest.stat().st_size > 2048:
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != directory.name or data.get("target") != target
                or not _artifact(archive, data)):
            return None
        package = {"version": directory.name, "target": target, "label": TARGETS[target],
                   "size": data["size"], "sha256": data["sha256"],
                   "url": reverse("desktop_release_download", args=[directory.name, target])}
        installer = data.get("installer")
        if target.startswith("win32-") and _artifact(base.with_suffix(".exe"), installer):
            package["installer"] = {"size": installer["size"], "sha256": installer["sha256"],
                                    "url": reverse("desktop_release_installer", args=[directory.name, target])}
        return package
    except (OSError, ValueError):
        return None


def available_packages(targets=ACTIVE_TARGETS):
    root = Path(settings.DESKTOP_RELEASE_DIR)
    try:
        versions = sorted((p for p in root.iterdir() if VERSION.fullmatch(p.name)),
                          key=lambda p: tuple(map(int, p.name.split("."))), reverse=True)
    except OSError:
        return []
    latest = {}
    for directory in versions:
        for target in targets:
            if target not in latest and (package := _package(directory, target)):
                latest[target] = package
        if len(latest) == len(targets):
            break
    return [latest[target] for target in targets if target in latest]


@never_cache
@require_safe
def latest(request, target):
    if target not in TARGETS:
        raise Http404
    releases = available_packages([target]) if target in ACTIVE_TARGETS else []
    return JsonResponse({"release": releases[0] if releases else None})


@require_safe
def download(request, version, target, installer=False):
    directory = Path(settings.DESKTOP_RELEASE_DIR) / version
    package = _package(directory, target) if VERSION.fullmatch(version) else None
    if not package or (installer and "installer" not in package):
        raise Http404
    artifact = package["installer"] if installer else package
    extension, mime = ("exe", "application/octet-stream") if installer else ("zip", "application/zip")
    archive = directory / f"EnGenie-{target}.{extension}"
    if request.method == "HEAD":
        response = HttpResponse(content_type=mime)
    elif isinstance(request, ASGIRequest):
        # A synchronous FileResponse iterator would be buffered in full under ASGI.
        async def chunks():
            with archive.open("rb") as stream:
                while block := await asyncio.to_thread(stream.read, 512 * 1024):
                    yield block
        response = StreamingHttpResponse(chunks(), content_type=mime)
    else:
        response = FileResponse(archive.open("rb"), content_type=mime)
    response["Content-Length"] = str(artifact["size"])
    response["Content-Disposition"] = content_disposition_header(True, f"EnGenie-{version}-{target}.{extension}")
    response["ETag"] = f'"{artifact["sha256"]}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


class PublishError(ValueError):
    """The uploaded files are not a complete build product; nothing has been stored."""


# An Electron portable package carries EnGenie.exe. Since 1.7.1 the Windows zip only wraps the
# WebView2 installer for older clients, and macOS carries the app bundle.
PROGRAMS = ("EnGenie.exe", "EnGenie-Setup.exe", "EnGenie.app/Contents/MacOS/EnGenie")


def _store(source, final):
    """Write through a sibling temporary file so a reader never sees a half-written package."""
    temporary = final.with_name(f"{final.name}.{secrets.token_hex(4)}.tmp")
    try:
        with temporary.open("wb") as target:
            for block in iter(lambda: source.read(512 * 1024), b""):
                target.write(block)
        os.replace(temporary, final)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _fingerprint(section):
    """(size, sha256) of a manifest section, or None when it is not a well-formed fingerprint."""
    if (not isinstance(section, dict) or type(section.get("size")) is not int
            or not 0 < section["size"] <= MAX_UPLOAD_BYTES
            or not re.fullmatch(r"[a-f0-9]{64}", str(section.get("sha256")))):
        return None
    return section["size"], section["sha256"]


def _verified(upload, fingerprint, magic, label):
    """Recompute an upload's size and SHA-256 against the manifest; leaves it rewound."""
    size, sha256 = fingerprint
    digest, total, head = hashlib.sha256(), 0, b""
    for block in iter(lambda: upload.read(512 * 1024), b""):
        head = head or block[:4]
        total += len(block)
        digest.update(block)
        if total > MAX_UPLOAD_BYTES:
            raise PublishError(f"{label}超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 上限。")
    if total != size or digest.hexdigest() != sha256:
        raise PublishError(f"{label}与清单不一致（大小或 SHA-256 不同）。请上传同一次构建产出的全部文件。")
    if magic and head[:len(magic)] != magic:
        raise PublishError(f"上传的{label}格式不对。")
    upload.seek(0)


def publish_package(archive, manifest, installer=None):
    """Verify a built package against its manifest and store it, the manifest last.

    ``npm run build`` leaves EnGenie-<target>.zip and a .json in release/<version>/; a Windows
    build since 1.7.1 also has EnGenie-<target>.exe and an "installer" section in the manifest.
    Every file's size and SHA-256 are recomputed here, so a truncated upload or files from
    different builds never replace a published package.
    """
    if len(manifest) > 2048:
        raise PublishError("清单不是构建产物（超过 2 KB）。")
    try:
        data = json.loads(manifest.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise PublishError("清单不是合法的 JSON 文件。") from None
    if not isinstance(data, dict):
        raise PublishError("清单不是 JSON 对象。")
    version, target = str(data.get("version") or ""), str(data.get("target") or "")
    if target not in TARGETS or not VERSION.fullmatch(version):
        raise PublishError(f"清单里的版本号或平台不合法：{version or '？'} / {target or '？'}。")
    package = _fingerprint(data)
    setup = _fingerprint(data.get("installer")) if "installer" in data else None
    if package is None:
        raise PublishError("清单里的 SHA-256 或文件大小不合法。")
    record = {"version": version, "target": target, "size": package[0], "sha256": package[1]}
    if "installer" in data:
        if not target.startswith("win32-") or setup is None:
            raise PublishError("清单里的 installer 段不合法。")
        if installer is None:
            raise PublishError("清单带有安装程序，请同时选择同一次构建的 EnGenie-<平台>.exe。")
        record["installer"] = {"size": setup[0], "sha256": setup[1]}
    elif installer is not None:
        raise PublishError("清单没有 installer 段，却上传了 exe；请确认几个文件来自同一次构建。")
    _verified(archive, package, b"PK\x03\x04", "ZIP 安装包")
    try:
        with zipfile.ZipFile(archive) as zipped:
            names = {name[2:] if name.startswith("./") else name for name in zipped.namelist()}
    except (OSError, ValueError, zipfile.BadZipFile):
        raise PublishError("ZIP 安装包损坏或不完整。") from None
    if not any(name == program or name.endswith("/" + program) for program in PROGRAMS for name in names):
        raise PublishError("ZIP 里没有 EnGenie 程序，不是桌面端安装包。")
    if installer is not None:
        _verified(installer, setup, b"MZ", "安装程序")
    directory = Path(settings.DESKTOP_RELEASE_DIR) / version
    directory.mkdir(parents=True, exist_ok=True)
    archive.seek(0)  # the directory listing above moved the read position
    _store(archive, directory / f"EnGenie-{target}.zip")
    if installer is not None:
        _store(installer, directory / f"EnGenie-{target}.exe")
    _store(io.BytesIO((json.dumps(record) + "\n").encode("utf-8")), directory / f"EnGenie-{target}.json")
    return _package(directory, target)


@login_required
@user_passes_test(lambda u: u.is_staff or u.is_superuser, login_url="/accounts/login/")
@require_http_methods(["GET", "POST"])
def publish(request):
    """全局管理员发布桌面安装包：上传构建产出的 ZIP、同名 JSON，Windows 1.7.1 起再加 exe。

    容器部署没有能把文件复制进 /data 的人，这个页面是唯一的发布入口；核对通过后主页
    和客户端的「检查更新」立即读到新版本。
    """
    error = published = None
    if request.method == "POST":
        archive, manifest = request.FILES.get("archive"), request.FILES.get("manifest")
        try:
            if archive is None or manifest is None:
                raise PublishError("请同时选择 ZIP 安装包和同名 JSON 清单。")
            published = publish_package(archive, manifest.read(), request.FILES.get("installer"))
        except PublishError as exc:
            error = str(exc)
        except OSError:
            error = "发布目录不可写，安装包没有保存。"
    return render(request, "kb/desktop_publish.html", {
        "packages": available_packages(), "published": published, "error": error,
        "max_mb": MAX_UPLOAD_BYTES // (1024 * 1024)})
