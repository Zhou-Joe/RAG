"""Authenticated personal inference settings; secrets never go back to the browser."""
import io
from cryptography.fernet import InvalidToken
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from kb.feed_credentials import _cipher
from kb.models import PersonalService, SiteConfig
from kb.personal_services import DEFAULTS, PersonalTransport, normalize_base, route_for


def _read_form(post, row, default):
    base = normalize_base(post.get("base_url", "").strip(), row.kind)
    model = default["model"] if row.kind == "embedding" else (post.get("model") or "").strip()
    if not model and row.kind == "ocr":
        model = default["model"]
    if not model or len(model) > 200:
        raise ValueError("请填写模型名称。")
    key = post.get("api_key", "")
    if len(key) > 8000 or any(ord(c) < 32 or ord(c) == 127 for c in key):
        raise ValueError("API 密钥格式无效。")
    if row.base_url != base or post.get("clear_key") == "on":
        row.encrypted_key = ""
    if key:
        row.encrypted_key = _cipher(create=True).encrypt(key.encode()).decode()
    row.base_url, row.model = base, model
    row.dimensions = default["dimensions"] if row.kind == "embedding" else None


def _test(route):
    if route.kind == "embedding":
        from kb.personal_embedding import embed
        embed(route, "embed_query", "Connection test")
    elif route.kind == "llm":
        from kb.config import llm_settings, probe_completion_options
        from kb.personal_chat import request_completion
        cfg = llm_settings(read_only=True)
        request_completion(route, {"messages": [{"role": "user", "content": "Reply OK."}],
                                   **probe_completion_options(cfg)}, 60 if cfg.get("reasoning_effort") else 15)
    else:
        from PIL import Image, ImageDraw
        from kb.ovisocr import MARKDOWN_TASK, OvisBackend, PageError
        image = Image.new("RGB", (160, 64), "white")
        ImageDraw.Draw(image).text((12, 20), "EnGenie OCR test", fill="black")
        backend = OvisBackend(route.base, route.model, api_key=route.key, timeout=20,
                              transport=PersonalTransport(route))
        try:
            if backend.uses_items_api():
                return backend.test_batch()
            if backend.page_batch_size() > 1:
                png = io.BytesIO()
                image.save(png, "PNG")
                results = backend.batch_pages([png.getvalue()], MARKDOWN_TASK)
                # A per-page PageError is not a successful test: fall through, recognize() raises it.
                if results is not None and not isinstance(results[0], PageError):
                    return
            backend.recognize(image)
        finally:
            backend.close()


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def services(request):
    user = request.user
    if request.method == "POST":
        kind, action = request.POST.get("kind"), request.POST.get("action")
        if kind not in DEFAULTS or action not in {"save", "test", "reset"}:
            return JsonResponse({"ok": False}, status=400)
        ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        error = False
        try:
            if action == "reset":
                PersonalService.objects.filter(user=user, kind=kind).delete()
                message = "已恢复使用系统默认服务。"
            else:
                default = DEFAULTS[kind]()
                with transaction.atomic():
                    row = PersonalService.objects.select_for_update().filter(user=user, kind=kind).first()
                    row = row or PersonalService(user=user, kind=kind)
                    _read_form(request.POST, row, default)
                    if action == "save":
                        row.save()
                        message = "个人服务已保存。"
                if action == "test":
                    route = route_for(row, user, default, SiteConfig.get())
                    try:
                        _test(route)
                    except Exception:
                        raise ValueError("个人服务测试失败，请检查地址、模型和密钥。运行时将使用系统默认服务。") from None
                    message = "个人服务测试成功。"
        except InvalidToken:
            message, error = "API 密钥格式无效。", True
        except ValueError as exc:
            message, error = str(exc), True
        if ajax:
            return JsonResponse({"ok": not error, "message": message}, status=400 if error else 200)
        (messages.error if error else messages.success)(request, message)
        return redirect("accounts:services")

    saved = {row.kind: row for row in PersonalService.objects.filter(user=user)}
    cards = []
    site = SiteConfig.get()
    for kind, title in PersonalService.Kind.choices:
        default = DEFAULTS[kind]()
        row = saved.get(kind)
        issue = ""
        if row:
            try:
                route_for(row, user, default, site)
            except (InvalidToken, ValueError) as exc:
                issue = str(exc) or "API 密钥格式无效。"
        cards.append({"issue": issue, "kind": kind, "title": title, "saved": bool(row),
                      "base": row.base_url if row else "", "model": row.model if row else default["model"],
                      "default_model": default["model"], "dimensions": default.get("dimensions"),
                      "has_key": bool(row and row.encrypted_key)})
    return render(request, "accounts/services.html", {"services": cards})
