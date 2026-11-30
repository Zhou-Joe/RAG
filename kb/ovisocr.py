"""Render PDFs locally and convert OvisOCR3 pages to EnGenie's ingestion format.

Inference runs on the configured OvisOCR3 task API or OpenAI-compatible API.
"""
from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import math
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .pdf_pages import PdfError, PdfPages


PROMPT = (Path(__file__).parent / "prompts" / "ovisocr3_document_structured.txt").read_text(encoding="utf-8")
STRUCTURED_TASK = "document_structured"
MARKDOWN_TASK = "document_markdown"
BATCH_SIZE = 8
_CATEGORIES = {
    "abstract", "algorithm", "aside_text", "chart", "content", "display_formula",
    "doc_title", "figure_title", "footer", "footer_image", "footnote", "formula_number",
    "header", "header_image", "image", "inline_formula", "number", "paragraph_title",
    "reference_content", "seal", "table", "text", "vertical_text", "vision_footnote",
}
_VISUAL_CATEGORIES = {"chart", "footer_image", "header_image", "image"}
_CROP_REF = re.compile(r"(?:[^\s\"'<>()]*/)?images/bbox_(\d+)_(\d+)_(\d+)_(\d+)\.jpg")
_MARKDOWN_TABLE = re.compile(r"(<table\b[^>]*>.*?</table\s*>)", re.IGNORECASE | re.DOTALL)
_IMAGE_TAG = re.compile(r"<img\b[^>]*>|!\[[^\]]*\]\([^)]*\)", re.IGNORECASE)


class ParseError(RuntimeError):
    """An explicit failure; incomplete or ungrounded results must not be indexed."""


@contextmanager
def _inference_errors():
    try:
        yield
    except httpx.HTTPStatusError as exc:
        raise ParseError(f"OvisOCR3 inference failed (HTTP {exc.response.status_code})") from exc
    except httpx.HTTPError as exc:
        raise ParseError("Cannot connect to the configured OvisOCR3 API") from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ParseError("OvisOCR3 inference service returned an invalid response") from exc


def structured_blocks(raw: str) -> list[dict]:
    """Accept the documented JSON contract, optionally surrounded by a JSON fence."""
    text = raw.strip()
    if text.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
        if not match:
            raise ParseError("OvisOCR3 returned an invalid JSON fence")
        text = match[1]
    try:
        blocks = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ParseError("OvisOCR3 returned invalid structured JSON") from exc
    if not isinstance(blocks, list):
        raise ParseError("OvisOCR3 must return a JSON array of page regions")
    for block in blocks:
        if (not isinstance(block, dict) or not isinstance(block.get("category"), str)
                or block["category"] not in _CATEGORIES):
            raise ParseError("OvisOCR3 returned an unsupported region category")
        if not isinstance(block.get("content"), str):
            raise ParseError("OvisOCR3 returned a region without string content")
        _validate_box(block.get("bbox"))
    return blocks


def _validate_box(box) -> list[float]:
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) or not 0 <= v <= 1000 for v in box)
            or box[0] >= box[2] or box[1] >= box[3]):
        raise ParseError("OvisOCR3 returned an invalid page bounding box")
    return list(box)


class OvisBackend:
    def __init__(self, base_url: str, model: str, *, api_key: str = "", timeout: float = 600,
                 max_tokens: int = 16384, transport=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self._task_api = False if urlsplit(self.base_url).path.endswith("/v1") else None
        self.tasks = ()
        self._batch_available = None
        self.client = httpx.Client(timeout=timeout, transport=transport,
                                   headers={"Authorization": f"Bearer {api_key}"} if api_key else {})

    def close(self):
        self.client.close()

    def uses_task_api(self) -> bool:
        """Discover the task API once, before sending a page to the endpoint."""
        if self._task_api is None:
            response = self.client.get(f"{self.base_url}/tasks", timeout=10)
            if response.status_code in (404, 405):
                self._task_api = False
            else:
                response.raise_for_status()
                payload = response.json()
                tasks = payload.get("tasks") if isinstance(payload, dict) else None
                if not isinstance(tasks, list) or not any(t in tasks for t in (MARKDOWN_TASK, STRUCTURED_TASK)):
                    raise ParseError("OvisOCR3 task API must advertise document_markdown or document_structured")
                self.tasks = tuple(tasks)
                self._task_api = True
        return self._task_api

    def page_batch_size(self) -> int:
        with _inference_errors():
            if self.uses_task_api() and MARKDOWN_TASK in self.tasks and self._batch_available is not False:
                return BATCH_SIZE
        return 1

    def batch_pages(self, png_pages: list[bytes], task: str) -> list[str] | None:
        """Return one result per input page. Older task servers can fall back to /ocr."""
        with _inference_errors():
            payload = {
                "pages": [{"b64": base64.b64encode(png).decode("ascii")} for png in png_pages],
                "task": task,
                "batch_size": BATCH_SIZE,
            }
            if task == STRUCTURED_TASK:
                payload["max_tokens"] = self.max_tokens
            response = self.client.post(f"{self.base_url}/ocr_batch", json=payload)
            if (response.status_code in (404, 405) and self._batch_available is None
                    and STRUCTURED_TASK in self.tasks):
                self._batch_available = False
                return None
            response.raise_for_status()
            result = response.json()
            texts = result.get("texts")
            if (not isinstance(texts, list) or len(texts) != len(png_pages)
                    or not all(isinstance(text, str) for text in texts)
                    or result.get("pages", len(texts)) != len(texts)
                    or result.get("task", task) != task):
                raise ParseError("OvisOCR3 batch must return one result per requested page")
            if (result.get("finish_reason", "stop") != "stop" or
                    ("finish_reasons" in result and result["finish_reasons"] != ["stop"] * len(texts))):
                raise ParseError("OvisOCR3 did not finish all pages in the batch")
            self._batch_available = True
            return texts

    def _task_completion(self, encoded: str) -> tuple[str, str]:
        response = self.client.post(f"{self.base_url}/ocr", json={
            "images": [{"b64": encoded}], "task": STRUCTURED_TASK,
            "max_tokens": self.max_tokens,
        })
        response.raise_for_status()
        result = response.json()
        return result["text"], result.get("finish_reason", "stop")

    def _chat_completion(self, encoded: str) -> tuple[str, str]:
        response = self.client.post(f"{self.base_url}/chat/completions", json={
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + encoded}},
                {"type": "text", "text": PROMPT},
            ]}],
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            "mm_processor_kwargs": {"images_kwargs": {
                "min_pixels": 448 * 448, "max_pixels": 2880 * 2880,
            }},
        })
        response.raise_for_status()
        choice = response.json()["choices"][0]
        return choice["message"]["content"], choice.get("finish_reason")

    def recognize(self, image: Image.Image) -> list[dict]:
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
        with _inference_errors():
            if self.uses_task_api():
                content, finish_reason = self._task_completion(encoded)
            else:
                content, finish_reason = self._chat_completion(encoded)
            if finish_reason != "stop":
                raise ParseError("OvisOCR3 did not finish the page (possibly token truncation)")
            if not isinstance(content, str):
                raise ParseError("OvisOCR3 returned no page content")
            return structured_blocks(content)


def _crop(image: Image.Image, box, assets: dict[str, bytes]) -> str:
    box = _validate_box(box)
    width, height = image.size
    pixels = (round(box[0] * width / 1000), round(box[1] * height / 1000),
              round(box[2] * width / 1000), round(box[3] * height / 1000))
    if pixels[0] >= pixels[2] or pixels[1] >= pixels[3]:
        raise ParseError("OvisOCR3 returned a figure too small to crop")
    crop = image.crop(pixels)
    try:
        buffer = io.BytesIO()
        crop.save(buffer, format="JPEG", quality=90)
    finally:
        crop.close()
    raw = buffer.getvalue()
    name = hashlib.sha256(raw).hexdigest() + ".jpg"
    assets[name] = raw
    return f"images/{name}"


def page_content(blocks: list[dict], image: Image.Image, page_idx: int,
                 assets: dict[str, bytes]) -> tuple[str, list[dict]]:
    """Keep reading order and the same 0–1000, top-left boxes used by EnGenie."""
    markdown = []
    content_list = []
    for block in blocks:
        category, text = block["category"], block["content"].strip()
        entry = {"page_idx": page_idx, "bbox": list(block["bbox"])}
        if category in _VISUAL_CATEGORIES:
            path = _crop(image, block["bbox"], assets)
            entry.update(type="chart" if category == "chart" else "image", img_path=path)
            markdown.append(f"![]({path})")
        else:
            # Tables can also refer to figure crops (e.g. diagrams in table cells).
            text = _CROP_REF.sub(lambda m: _crop(image, list(map(int, m.groups())), assets), text)
            if category == "table":
                entry.update(type="table", table_body=text)
            elif category in {"display_formula", "inline_formula"}:
                entry.update(type="equation", text=text)
                if not text.startswith(("$", "\\[", "\\(")):
                    text = f"$$\n{text}\n$$" if category == "display_formula" else f"${text}$"
            else:
                entry.update(type="text", text=text)
                if category in {"header", "footer", "number"}:
                    entry["type"] = {"number": "page_number"}.get(category, category)
                    entry["in_markdown"] = True
                if category in {"doc_title", "paragraph_title"}:
                    entry["text_level"] = 1 if category == "doc_title" else 2
                if category in {"doc_title", "paragraph_title"} and text and not text.startswith("#"):
                    text = ("# " if category == "doc_title" else "## ") + text
            if text:
                markdown.append(text)
        content_list.append(entry)
    return "\n\n".join(markdown), content_list


def markdown_page_content(markdown: str, image: Image.Image, page_idx: int,
                          assets: dict[str, bytes]) -> tuple[str, list[dict]]:
    """Keep original page numbers and only record coordinates supplied by OCR."""
    entries = []

    def crop_reference(match):
        box = list(map(int, match.groups()))
        path = _crop(image, box, assets)
        entries.append({"type": "image", "page_idx": page_idx, "bbox": box, "img_path": path})
        return path

    parts = []
    for index, part in enumerate(_MARKDOWN_TABLE.split(markdown.strip())):
        if index % 2:
            # The document renderer accepts one HTML table per line.
            table = _CROP_REF.sub(crop_reference, " ".join(part.splitlines()))
            entries.append({"type": "table", "page_idx": page_idx, "table_body": table})
            parts.append("\n\n" + table + "\n\n")
        else:
            lines = []
            for line in part.split("\n"):
                line = _CROP_REF.sub(crop_reference, line)
                lines.append(line)
                text = _IMAGE_TAG.sub("", line).strip()
                if text:
                    entries.append({"type": "text", "page_idx": page_idx, "text": text})
            parts.append("\n".join(lines))
    if not entries:
        entries.append({"type": "text", "page_idx": page_idx, "text": ""})
    return "".join(parts).strip(), entries


def _render_batches(document, backend, max_side, on_progress):
    """Hold at most one request's PNGs and yield each alongside its matching OCR result."""
    total = len(document)
    start = 0
    while start < total:
        location = f"Page {start + 1}/{total}"
        try:
            batch_size = backend.page_batch_size()
            end = min(start + batch_size, total)
            if batch_size > 1:
                location = f"Pages {start + 1}-{end}/{total}"
            if on_progress:
                pages = f"{start + 1}–{end}" if end > start + 1 else str(end)
                action = "批量解析" if batch_size > 1 else "正在解析"
                on_progress(f"OvisOCR3：{action}第 {pages}/{total} 页…")
            saved = [document.saved_inputs(i) for i in range(start, end)]
            # Add the native saved values after OCR so an outdated widget appearance
            # cannot be read as a second, conflicting value. Flattened text is still rendered.
            pngs = [document.render(i, image_format="PNG", max_side=max_side, scale_cap=200 / 72,
                                    draw_forms=not any(entry["pdf_input"] == "field" for entry in entries))
                    for i, entries in zip(range(start, end), saved)]
            task = MARKDOWN_TASK if MARKDOWN_TASK in backend.tasks else STRUCTURED_TASK
            texts = backend.batch_pages(pngs, task) if batch_size > 1 else None
        except ParseError as exc:
            raise ParseError(f"{location}: {exc}") from exc
        for offset, png in enumerate(pngs):
            yield start + offset, png, task, texts[offset] if texts is not None else None, saved[offset]
        start = end


def parse_pdf(source: Path, backend: OvisBackend, *, max_side: int = 2400,
              max_pages: int = 2000, on_progress: Callable[[str], None] | None = None
              ) -> tuple[str, dict[str, str], list]:
    """Render using the app's thread-safe PDFium wrapper, then parse pages over HTTP."""
    markdown, content_list, images = [], [], {}
    image_bytes = 0
    try:
        with PdfPages(source) as document:
            total = len(document)
            if not 0 < total <= max_pages:
                raise ParseError(f"PDF must contain between 1 and {max_pages} pages")
            for index, png, task, result, saved in _render_batches(document, backend, max_side, on_progress):
                assets = {}
                try:
                    with Image.open(io.BytesIO(png)) as rendered, rendered.convert("RGB") as image:
                        if task == MARKDOWN_TASK and result is not None:
                            text, entries = markdown_page_content(result, image, index, assets)
                            from .ocr_geometry import fill_pdf_boxes
                            fill_pdf_boxes(document, index, entries)
                        else:
                            regions = backend.recognize(image) if result is None else structured_blocks(result)
                            text, entries = page_content(regions, image, index, assets)
                    # Stored values are authoritative even when a widget's appearance is stale.
                    if saved:
                        paragraphs = set(text.split("\n\n"))
                        additions = []
                        for entry in saved:
                            literal = html.escape(entry["text"], quote=False)
                            literal = re.sub(r"([\\`*_\[\]!#|~])", r"\\\1", literal)
                            if literal not in paragraphs:
                                paragraphs.add(literal)
                                additions.append(literal)
                        if additions:
                            heading = f"### 第 {index + 1} 页 · PDF 已保存的表单与批注"
                            text = "\n\n".join(filter(None, (text, heading, *additions)))
                        entries.extend(saved)
                    markdown.append(text)
                    content_list.extend(entries)
                    for name, raw in assets.items():
                        if name not in images:
                            image_bytes += len(raw)
                            if image_bytes > 512 * 1024 * 1024:
                                raise ParseError("Extracted figures exceed the 512 MB document limit")
                            images[name] = "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")
                except ParseError as exc:
                    raise ParseError(f"Page {index + 1}/{total}: {exc}") from exc
                if on_progress:
                    on_progress(f"OvisOCR3：已解析 {index + 1}/{total} 页")
    except PdfError as exc:
        raise ParseError("Cannot open PDF; it may be encrypted or damaged") from exc
    return "\n\n".join(markdown), images, content_list
