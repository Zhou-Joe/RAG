"""Serve the portable desktop packages published to this EnGenie installation."""
import asyncio
import json
import re
from pathlib import Path

from django.conf import settings
from django.core.handlers.asgi import ASGIRequest
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe


TARGETS = {
    "win32-x64": "Windows x64",
    "darwin-arm64": "Mac · Apple 芯片",
    "darwin-x64": "Mac · Intel",
    "win32-arm64": "Windows ARM64",
}
ACTIVE_TARGETS = ("win32-x64", "darwin-arm64")
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")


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
