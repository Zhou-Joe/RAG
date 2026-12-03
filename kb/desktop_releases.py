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
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")


def _package(directory, target):
    if target not in TARGETS or not VERSION.fullmatch(directory.name) or directory.is_symlink():
        return None
    base = directory / f"EnGenie-{target}"
    archive, manifest = base.with_suffix(".zip"), base.with_suffix(".json")
    try:
        if archive.is_symlink() or manifest.is_symlink() or manifest.stat().st_size > 2048:
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or data.get("version") != directory.name or data.get("target") != target
                or not re.fullmatch(r"[a-f0-9]{64}", str(data.get("sha256")))
                or type(data.get("size")) is not int or data["size"] < 1 or not archive.is_file()
                or archive.stat().st_size != data["size"]):
            return None
    except (OSError, ValueError):
        return None
    return {"version": directory.name, "target": target, "label": TARGETS[target],
            "size": data["size"], "sha256": data["sha256"],
            "url": reverse("desktop_release_download", args=[directory.name, target])}


def available_packages(targets=TARGETS):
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
    releases = available_packages([target])
    return JsonResponse({"release": releases[0] if releases else None})


@require_safe
def download(request, version, target):
    directory = Path(settings.DESKTOP_RELEASE_DIR) / version
    package = _package(directory, target) if VERSION.fullmatch(version) else None
    if not package:
        raise Http404
    archive = directory / f"EnGenie-{target}.zip"
    if request.method == "HEAD":
        response = HttpResponse(content_type="application/zip")
    elif isinstance(request, ASGIRequest):
        # A synchronous FileResponse iterator would be buffered in full under ASGI.
        async def chunks():
            with archive.open("rb") as stream:
                while block := await asyncio.to_thread(stream.read, 512 * 1024):
                    yield block
        response = StreamingHttpResponse(chunks(), content_type="application/zip")
    else:
        response = FileResponse(archive.open("rb"), content_type="application/zip")
    response["Content-Length"] = str(package["size"])
    response["Content-Disposition"] = content_disposition_header(True, f"EnGenie-{version}-{target}.zip")
    response["ETag"] = f'"{package["sha256"]}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
