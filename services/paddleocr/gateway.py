"""EnGenie document_structured adapter for PaddleOCR-VL-1.8 (native SDK or HPS)."""
import asyncio
import base64
import hmac
import json
import math
import os
import struct
from pathlib import Path

import aiohttp
from aiohttp import web

TASK = "document_structured"
MODEL = "PaddleOCR-VL-1.8"
LABELS = {
    "abstract", "algorithm", "aside_text", "chart", "content", "display_formula",
    "doc_title", "figure_title", "footer", "footer_image", "footnote", "formula_number",
    "header", "header_image", "image", "inline_formula", "number", "paragraph_title",
    "reference_content", "seal", "table", "text", "vertical_text", "vision_footnote",
}
ALIASES = {"figure": "image", "picture": "image", "title": "doc_title",
           "formula": "display_formula", "equation": "display_formula",
           "section_title": "paragraph_title", "page_number": "number",
           "chart_title": "figure_title", "table_title": "figure_title"}


def decode_png(encoded):
    # Allow only PNG bytes from the client. Never pass input URLs to Paddle.
    if not isinstance(encoded, str):
        raise ValueError
    png = base64.b64decode(encoded, validate=True)
    if len(png) < 45 or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError
    width, height = struct.unpack(">II", png[16:24])
    if min(width, height) < 1 or max(width, height) > 2400:
        raise ValueError
    return png, (width, height)


def regions(response, size):
    result = response["result"]
    page, = result["layoutParsingResults"]
    check_size(result.get("dataInfo", {}), size)
    output = layout_regions(page["prunedResult"], size)
    if not output and (page.get("markdown") or {}).get("text", "").strip():
        raise ValueError("text without layout")
    return output


def check_size(meta, size):
    if (meta.get("width", size[0]), meta.get("height", size[1])) != size:
        raise ValueError("coordinate frame changed")


def layout_regions(pruned, size):
    check_size(pruned, size)
    width, height = size
    blocks = pruned["parsing_res_list"]
    if not isinstance(blocks, list):
        raise ValueError("missing layout")
    output = []
    for block in blocks:
        label = block["block_label"]
        if not isinstance(label, str) or not label:
            raise ValueError("invalid block label")
        category = ALIASES.get(label, label)
        if category not in LABELS:
            category = "text"
        content = block.get("block_content")
        if category in {"image", "chart", "header_image", "footer_image"}:
            content = ""  # EnGenie crops the original pixels.
        if not isinstance(content, str):
            raise ValueError("non-text block")
        if category == "table":
            content = " ".join(content.strip().splitlines())
        box = block["block_bbox"]
        if not isinstance(box, list) or len(box) != 4:
            raise ValueError("missing bounding box")
        coords = []
        for v, bound in zip(box, (width, height, width, height)):
            if type(v) not in (float, int) or not math.isfinite(v) or not 0 <= v <= bound:
                raise ValueError("invalid coordinate")
            coords.append(round(1000 * v / bound, 3))
        if coords[0] >= coords[2] or coords[1] >= coords[3]:
            raise ValueError("empty bounding box")
        output.append({"category": category, "content": content, "bbox": coords})
    return output


def create_app(upstream, key, batch_size=2, page_limit=8, *, native=None):
    if not key or not 1 <= batch_size <= 2 or not 1 <= page_limit <= 16:
        raise ValueError("Check the gateway key and capacity limits")
    expected = b"Bearer " + key.encode("ascii")
    base = upstream.rstrip("/")
    session = None
    slots = asyncio.Semaphore(page_limit)
    active = 0

    @web.middleware
    async def authorize(request, handler):
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
            raise web.HTTPUnauthorized(headers={"WWW-Authenticate": "Bearer"})
        return await handler(request)

    async def connections(app):
        nonlocal session
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=505, sock_connect=5)) as client:
            session = client
            if native is None:
                yield
            else:
                async with native:
                    yield

    async def ready(request):
        try:
            path = "/health/ready" if native is None else "/health"
            async with session.get(base + path, timeout=aiohttp.ClientTimeout(total=8),
                                   allow_redirects=False) as resp:
                if resp.status == 200:
                    return web.json_response({"ready": True})
        except (aiohttp.ClientError, TimeoutError):
            pass
        raise web.HTTPServiceUnavailable(text="Paddle is not ready")

    async def prompts(request):
        return web.json_response({"model": MODEL, "prompts": [TASK], "max_batch_pages": batch_size})

    async def hps_infer(image, size):
        body = {"file": image, "fileType": 1, "useLayoutDetection": True,
                "useDocOrientationClassify": False, "useDocUnwarping": False,
                "useLayoutDeform": False, "visualize": False, "returnMarkdownImages": False,
                "restructurePages": False, "formatBlockContent": False}
        async with session.post(base + "/layout-parsing", json=body, allow_redirects=False) as resp:
            if resp.status == 429:
                raise web.HTTPTooManyRequests()
            if resp.status != 200:
                raise web.HTTPBadGateway(text=f"Paddle HTTP {resp.status}")
            data = await resp.json()
        if not isinstance(data, dict) or data.get("errorCode", 0) != 0:
            raise web.HTTPBadGateway(text="Paddle could not process the request")
        return regions(data, size)

    async def infer(index, item):
        try:
            image = item["image_base64"]
            png, size = decode_png(image)
        except (ValueError, KeyError, TypeError):
            return {"index": index, "status": "error", "error": "Invalid page PNG"}
        try:
            async with slots:
                if native is None:
                    output = await hps_infer(image, size)
                else:
                    page = await native.submit(png)
                    if page is None:
                        return {"index": index, "status": "error", "error": "Invalid page PNG"}
                    output = layout_regions(page, size)
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            raise web.HTTPBadGateway(text="Unexpected Paddle layout or coordinates") from None
        return {"index": index, "status": "ok",
                "markdown": json.dumps(output, ensure_ascii=False, separators=(",", ":"))}

    async def batch(request):
        nonlocal active
        # One event loop owns admission. Bound queued bodies as well as active pages.
        if active >= 16:
            raise web.HTTPTooManyRequests()
        active += 1
        try:
            try:
                data = await request.json()
            except (UnicodeError, ValueError, aiohttp.ContentTypeError):
                raise web.HTTPBadRequest(text="Expected JSON") from None
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not 1 <= len(items) <= batch_size or data.get("prompt_name") != TASK:
                raise web.HTTPBadRequest(text="Check items, prompt_name and max_batch_pages")
            jobs = [asyncio.create_task(infer(i, item)) for i, item in enumerate(items)]
            try:
                async with asyncio.timeout(540):
                    results = await asyncio.gather(*jobs)  # Input order, including failed items.
                return web.json_response({"prompt_name": TASK, "results": results})
            except TimeoutError:
                raise web.HTTPGatewayTimeout() from None
            except (aiohttp.ClientError, ValueError):
                raise web.HTTPBadGateway(text="Paddle unavailable or invalid JSON") from None
            finally:
                for job in jobs:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
        finally:
            active -= 1

    app = web.Application(client_max_size=72 * 1024 * 1024, middlewares=[authorize])
    app.cleanup_ctx.append(connections)
    app.router.add_get("/health/ready", ready)
    app.router.add_get("/v1/ocr/prompts", prompts)
    app.router.add_post("/v1/ocr/batch", batch)
    return app


if __name__ == "__main__":
    app = create_app(os.environ.get("HPS_URL", "http://paddleocr-vl-api:8080"),
                     Path(os.environ.get("KEY_FILE", "/run/secrets/ocr_key")).read_text().strip(),
                     int(os.getenv("MAX_BATCH_PAGES", "2")), int(os.getenv("PAGE_LIMIT", "8")))
    web.run_app(app, host="0.0.0.0", port=8081, access_log=None)
