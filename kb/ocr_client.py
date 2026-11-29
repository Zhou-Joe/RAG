"""Configured OvisOCR3 API client; model hosting is independent of EnGenie."""
from __future__ import annotations

from pathlib import Path

import httpx

_UNSUPPORTED_TASK = object()
_TRANSPORT = None  # Inference API transport in offline integration tests.


def _settings():
    from .config import ocr_settings
    return ocr_settings()


def probe(api_base: str = "", api_key: str = "", model: str = "") -> dict:
    from .ovisocr import MARKDOWN_TASK, OvisBackend, ParseError

    cfg = _settings()
    base = (api_base or cfg["api_base"]).rstrip("/")
    selected = model or cfg["model"]
    key = api_key or cfg["api_key"]
    try:
        backend = OvisBackend(base, selected, api_key=key, timeout=10, transport=_TRANSPORT)
        try:
            if backend.uses_task_api():
                detail = ("OvisOCR3 可达，已发布 document_markdown 任务。"
                          if MARKDOWN_TASK in backend.tasks else "OvisOCR3 可达，document_structured 任务已就绪。")
                return {"ok": True, "status": 200, "model": selected,
                        "detail": detail}
            response = backend.client.get(f"{base}/models")
        finally:
            backend.close()
        response.raise_for_status()
        available = response.json().get("data")
        if not isinstance(available, list) or selected not in [row.get("id") for row in available if isinstance(row, dict)]:
            return {"ok": False, "status": 200, "model": selected,
                    "detail": f"OvisOCR3 服务中未找到模型 {selected}，请检查模型名称。"}
        return {"ok": True, "status": 200, "model": selected,
                "detail": f"OvisOCR3 可达，模型 {selected} 已就绪。"}
    except httpx.HTTPStatusError as exc:
        return {"ok": False, "status": exc.response.status_code,
                "detail": f"OvisOCR3 连接失败（HTTP {exc.response.status_code}）"}
    except (httpx.HTTPError, ParseError, ValueError, TypeError, AttributeError) as exc:
        return {"ok": False, "status": 0, "detail": f"无法连接 OvisOCR3：{str(exc)[:160]}"}


def _with_backend(operation):
    from .ovisocr import OvisBackend, ParseError
    from .personal_services import PersonalTransport, current, failed
    route = current("ocr")
    if route:
        try:
            backend = OvisBackend(route.base, route.model, api_key=route.key,
                                  timeout=httpx.Timeout(120, connect=4), transport=PersonalTransport(route))
            try:
                result = operation(backend)
                if result is not _UNSUPPORTED_TASK:
                    return result
            finally:
                backend.close()
        except (ParseError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError):
            failed(route)
    cfg = _settings()
    backend = OvisBackend(cfg["api_base"], cfg["model"], api_key=cfg["api_key"], transport=_TRANSPORT)
    try:
        result = operation(backend)
        return [] if result is _UNSUPPORTED_TASK else result
    finally:
        backend.close()


def parse_pdf(path: Path, on_progress=None) -> tuple[str, dict[str, str], list]:
    from .ovisocr import parse_pdf as parse_pages
    return _with_backend(lambda backend: parse_pages(path, backend, on_progress=on_progress))


def page_regions(png: bytes) -> list[dict]:
    import io
    from PIL import Image
    from .ovisocr import STRUCTURED_TASK, structured_blocks

    def recognize(backend):
        size = backend.page_batch_size()
        if backend.uses_task_api() and STRUCTURED_TASK not in backend.tasks:
            return _UNSUPPORTED_TASK
        if size > 1:
            results = backend.batch_pages([png], STRUCTURED_TASK)
            if results is not None:
                return structured_blocks(results[0])
        with Image.open(io.BytesIO(png)) as image:
            return backend.recognize(image)
    return _with_backend(recognize)
