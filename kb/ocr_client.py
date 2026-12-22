"""OCR via the configured OvisOCR3 service or hosted PaddleOCR batches."""
from __future__ import annotations

from pathlib import Path

import httpx

from .ocr_models import PADDLE, provider_name
from .ocr_parallel import DEFAULT_CONCURRENCY

_UNSUPPORTED_TASK = object()
_TRANSPORT = None  # Inference API transport in offline integration tests.


def _settings():
    from .config import ocr_settings
    return ocr_settings()


def probe(api_base: str = "", api_key: str = "", model: str = "") -> dict:
    cfg = _settings()
    base = (api_base or cfg["api_base"]).rstrip("/")
    selected = model or cfg["model"]
    provider = provider_name(selected)
    same_route = base == cfg["api_base"].rstrip("/") and provider == provider_name(cfg["model"])
    key = api_key or (cfg["api_key"] if same_route else "")
    return _probe(base, key, selected, _TRANSPORT)


def probe_paddle_draft(user, site, base, key):
    """Use the existing scoped network policy, with only the explicitly supplied key."""
    from dataclasses import replace
    from .models import PersonalService
    from .personal_services import PersonalTransport, route_for
    draft = PersonalService(kind="ocr", base_url=base.strip(), model=PADDLE)
    route = replace(route_for(draft, user, {}, site), key=key.strip())
    return _probe(route.base, route.key, route.model, PersonalTransport(route))


def _probe(base, key, selected, transport):
    from .ovisocr import DISCOVERY_TIMEOUT, OvisBackend, ParseError, STRUCTURED_TASK

    provider = provider_name(selected)
    try:
        backend = OvisBackend(base, selected, api_key=key, timeout=45 if provider == PADDLE else DISCOVERY_TIMEOUT,
                              transport=transport)
        try:
            # 识别任务的选择见 OvisBackend.page_task：有版面任务就用它，插图才会被截出来嵌进正文。
            def chosen() -> str:
                if STRUCTURED_TASK in backend.tasks:
                    return "PDF 按版面任务识别（document_structured）。"
                return "PDF 按 Markdown 任务识别（document_markdown，不含版面信息）。"

            if backend.uses_items_api():
                if backend.batch_only:
                    backend.test_batch()
                    detail = "PaddleOCR-VL-1.8 批量接口已识别测试页。" + chosen()
                else:
                    detail = f"OvisOCR3 可达（批量解析接口，每次最多 {backend.items_batch_limit} 页）。" + chosen()
                return {"ok": True, "status": 200, "model": selected, "detail": detail}
            if backend.uses_task_api():
                return {"ok": True, "status": 200, "model": selected, "detail": "OvisOCR3 可达。" + chosen()}
            response = backend.client.get(f"{base}/models")
            response.raise_for_status()
            available = response.json().get("data")
            if not isinstance(available, list) or selected not in [row.get("id") for row in available if isinstance(row, dict)]:
                return {"ok": False, "status": 200, "model": selected,
                        "detail": f"OvisOCR3 服务中未找到模型 {selected}，请检查模型名称。"}
            # 模型列表不说明解析接口在不在：真正发页面的是 chat/completions，这条路 404 时每份 PDF 都会在
            # 第 1 页失败。只报「待确认」不判失败——个别网关对 GET 一律 404，POST 却正常。
            route = backend.client.get(f"{base}/chat/completions")
            if route.status_code == 404:
                return {"ok": None, "status": response.status_code, "model": selected,
                        "detail": f"OvisOCR3 可达，模型 {selected} 已就绪；但没有找到 chat/completions 接口，"
                                  "上传 PDF 会报 HTTP 404。请确认服务是 OpenAI 兼容接口，或改填它的任务接口地址。"}
            return {"ok": True, "status": response.status_code, "model": selected,
                    "detail": f"OvisOCR3 可达，模型 {selected} 已就绪。"}
        finally:
            backend.close()
    except httpx.HTTPStatusError as exc:
        return {"ok": False, "status": exc.response.status_code,
                "detail": f"{provider} 连接失败（HTTP {exc.response.status_code}）"}
    except (httpx.HTTPError, ParseError, ValueError, TypeError, AttributeError) as exc:
        cause = exc.__cause__
        status = cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else 0
        detail = str(exc).replace(key, "…") if key else str(exc)
        return {"ok": False, "status": status, "detail": f"无法连接 {provider}：{detail[:160]}"}


def _with_backend(operation):
    from .ovisocr import OvisBackend, ParseError
    from .personal_services import PersonalTransport, current, failed
    cfg = _settings()
    concurrency = cfg.get("concurrency", DEFAULT_CONCURRENCY)
    route = current("ocr")
    if route:
        try:
            # 一批最多 5 页，密集页面要跑几分钟：读取超时与站点服务一致，否则批量总在个人路由上超时后退回站点服务
            backend = OvisBackend(route.base, route.model, api_key=route.key, concurrency=concurrency,
                                  timeout=httpx.Timeout(600, connect=4), transport=PersonalTransport(route))
            try:
                result = operation(backend)
                if result is not _UNSUPPORTED_TASK:
                    return result
            finally:
                backend.close()
        except (ParseError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError):
            failed(route)
    backend = OvisBackend(cfg["api_base"], cfg["model"], api_key=cfg["api_key"], concurrency=concurrency,
                          transport=_TRANSPORT)
    try:
        result = operation(backend)
        return [] if result is _UNSUPPORTED_TASK else result
    finally:
        backend.close()


def parse_pdf(path: Path, on_progress=None) -> tuple[str, dict[str, str], list]:
    from .ovisocr import parse_pdf as parse_pages
    return _with_backend(lambda backend: parse_pages(path, backend, on_progress=on_progress))


def page_regions(png: bytes) -> list[dict]:
    from .ovisocr import STRUCTURED_TASK

    def recognize(backend):
        backend.page_batch_size()  # finishes protocol discovery before the service's tasks are checked
        if backend.uses_task_api() or backend.uses_items_api():
            if STRUCTURED_TASK not in backend.tasks:
                return _UNSUPPORTED_TASK
        return backend.recognize_png(png)
    return _with_backend(recognize)
