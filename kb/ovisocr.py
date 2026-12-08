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
from time import monotonic
from typing import Callable
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .ocr_queue import SERVER_ERROR, UNREACHABLE
from .pdf_pages import PdfError, PdfPages


PROMPT = (Path(__file__).parent / "prompts" / "ovisocr3_document_structured.txt").read_text(encoding="utf-8")
STRUCTURED_TASK = "document_structured"
MARKDOWN_TASK = "document_markdown"
BATCH_SIZE = 8
BATCH_SECONDS_TARGET = 240  # per hosted batch; the request timeout is 600 s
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
    """The service could not be used: connection, HTTP status or a malformed response.

    The whole document fails, because nothing shows which pages would have been fine.
    """


class ServiceUnavailable(ParseError):
    """The OCR service could not be reached or answered with a server error. Nothing is known about
    the document: it keeps its file and its place in the queue until the service answers."""


class PageError(ParseError):
    """One page's result is unusable (truncated, failed or invalid). Only that page is affected;
    parse_pdf retries it alone and otherwise marks it, so the other pages are still indexed.
    """


@contextmanager
def _inference_errors():
    try:
        yield
    except PageError:
        raise
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        # Overload and rate limiting pass; a 4xx says the request or the setup is wrong.
        error = ServiceUnavailable if status >= 500 or status == 429 else ParseError
        raise error(SERVER_ERROR.format(status=status)) from exc
    except httpx.HTTPError as exc:
        raise ServiceUnavailable(UNREACHABLE) from exc
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ParseError("OvisOCR3 inference service returned an invalid response") from exc


def structured_blocks(raw: str) -> list[dict]:
    """Accept the documented JSON contract, optionally surrounded by a JSON fence."""
    text = raw.strip()
    if text.startswith("```"):
        match = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL | re.IGNORECASE)
        if not match:
            raise PageError("OvisOCR3 returned an invalid JSON fence")
        text = match[1]
    try:
        blocks = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise PageError("OvisOCR3 returned invalid structured JSON") from exc
    if not isinstance(blocks, list):
        raise PageError("OvisOCR3 must return a JSON array of page regions")
    for block in blocks:
        if (not isinstance(block, dict) or not isinstance(block.get("category"), str)
                or block["category"] not in _CATEGORIES):
            raise PageError("OvisOCR3 returned an unsupported region category")
        if not isinstance(block.get("content"), str):
            raise PageError("OvisOCR3 returned a region without string content")
        _validate_box(block.get("bbox"))
    return blocks


def _validate_box(box) -> list[float]:
    if (not isinstance(box, (list, tuple)) or len(box) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float))
                   or not math.isfinite(v) or not 0 <= v <= 1000 for v in box)
            or box[0] >= box[2] or box[1] >= box[3]):
        raise PageError("OvisOCR3 returned an invalid page bounding box")
    return list(box)


class OvisBackend:
    def __init__(self, base_url: str, model: str, *, api_key: str = "", timeout: float = 600,
                 max_tokens: int = 16384, transport=None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self._task_api = False if urlsplit(self.base_url).path.endswith("/v1") else None
        self._items_api = None  # 平台托管服务（MinerU-compatible）的发现结果，见 uses_items_api
        self._items_batch_url = ""
        self.items_batch_limit = 1
        self._slowest_page_s = 0.0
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

    def uses_items_api(self) -> bool:
        """Detect the hosted OvisOCR3 service (MinerU-compatible): tasks under /ocr/prompts, pages to /ocr/batch.

        The bundled service's /tasks is checked first. Without it this service also answers
        /v1/models, which alone would make it look OpenAI-compatible; every page would then 404.
        """
        if self._items_api is None:
            self._items_api = False
            if not self.uses_task_api():
                root = (self.base_url if urlsplit(self.base_url).path.rstrip("/").endswith("/v1")
                        else self.base_url + "/v1")
                response = self.client.get(f"{root}/ocr/prompts", timeout=10)
                if response.status_code == 200:
                    try:
                        payload = response.json()
                    except ValueError:
                        payload = None
                    prompts = payload.get("prompts") if isinstance(payload, dict) else None
                    if isinstance(prompts, list):
                        if not any(t in prompts for t in (MARKDOWN_TASK, STRUCTURED_TASK)):
                            raise ParseError("OvisOCR3 batch API must advertise document_markdown or document_structured")
                        self.tasks = tuple(prompts)
                        limit = payload.get("max_batch_pages")
                        self.items_batch_limit = min(limit, BATCH_SIZE) if isinstance(limit, int) and limit > 0 else 1
                        self._items_batch_url = f"{root}/ocr/batch"
                        self._items_api = True
        return self._items_api

    def page_task(self) -> str:
        """The task every page is recognized with: the layout task wherever the service offers it.

        Only it reports where each block lies and what it is, so figures such as flow charts and
        wiring diagrams are cut out and embedded in the text. The Markdown task yields a figure
        only when the model writes a crop box of its own accord.
        """
        return STRUCTURED_TASK if STRUCTURED_TASK in self.tasks else MARKDOWN_TASK

    def page_batch_size(self) -> int:
        with _inference_errors():
            if self.uses_items_api():
                # Layout pages go one at a time. Pages run one after another inside a batch, so a
                # batch is no faster, and alone each page keeps the whole request timeout.
                if self.page_task() != MARKDOWN_TASK:
                    return 1
                # A batch of dense pages can outlive the 600 s request timeout. The first batch is
                # a single page; later ones fit the time budget.
                if not self._slowest_page_s:
                    return 1
                return max(1, min(self.items_batch_limit, int(BATCH_SECONDS_TARGET / self._slowest_page_s)))
            if self.uses_task_api() and self.page_task() == MARKDOWN_TASK and self._batch_available is not False:
                return BATCH_SIZE
        return 1

    def note_batch_duration(self, pages: int, seconds: float) -> None:
        """Keep the slowest page seen; later batches are sized from it."""
        self._slowest_page_s = max(self._slowest_page_s, seconds / max(pages, 1))

    def batch_pages(self, png_pages: list[bytes], task: str) -> list | None:
        """One entry per input page in order: its text, or a PageError for that page alone.

        Older task servers can fall back to /ocr (None). A reply that does not account for
        every page is a service fault and fails the whole request.
        """
        with _inference_errors():
            if self.uses_items_api():
                return self._items_batch(png_pages, task)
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
            texts, reasons = result.get("texts"), result.get("finish_reasons")
            if (not isinstance(texts, list) or len(texts) != len(png_pages)
                    or result.get("pages", len(texts)) != len(texts)
                    or result.get("task", task) != task
                    or (reasons is not None and (not isinstance(reasons, list) or len(reasons) != len(texts)))):
                raise ParseError("OvisOCR3 batch must return one result per requested page")
            self._batch_available = True
            unfinished = PageError("OvisOCR3 did not finish the page (output truncated)")
            return [unfinished if not isinstance(text, str) or reason != "stop" or
                    result.get("finish_reason", "stop") != "stop" else text
                    for text, reason in zip(texts, reasons or ["stop"] * len(texts))]

    def _items_batch(self, png_pages: list[bytes], task: str) -> list:
        """One entry per page in order; the hosted service reports truncated and failed pages itself."""
        response = self.client.post(self._items_batch_url, json={
            "items": [{"image_base64": base64.b64encode(png).decode("ascii")} for png in png_pages],
            "prompt_name": task, "max_tokens": self.max_tokens,
        })
        response.raise_for_status()
        results = response.json().get("results")
        if (not isinstance(results, list) or len(results) != len(png_pages)
                or not all(isinstance(result, dict) for result in results)):
            raise ParseError("OvisOCR3 batch must return one result per requested page")
        pages = []
        for result in results:
            if result.get("truncated"):
                pages.append(PageError("OvisOCR3 did not finish the page (output truncated)"))
            elif result.get("status") != "ok" or not isinstance(result.get("markdown"), str):
                reason = str(result.get("error") or "")[:120]
                pages.append(PageError("OvisOCR3 did not parse the page" + (f": {reason}" if reason else "")))
            else:
                pages.append(result["markdown"])
        return pages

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
        png = buffer.getvalue()
        encoded = base64.b64encode(png).decode("ascii")
        with _inference_errors():
            if self.uses_items_api():
                content = self._items_batch([png], STRUCTURED_TASK)[0]
                if isinstance(content, PageError):
                    raise content
            else:
                content, finish_reason = (self._task_completion(encoded) if self.uses_task_api()
                                          else self._chat_completion(encoded))
                if finish_reason != "stop":
                    raise PageError("OvisOCR3 did not finish the page (output truncated)")
            if not isinstance(content, str):
                raise PageError("OvisOCR3 returned no page content")
            return structured_blocks(content)


def _crop(image: Image.Image, box, assets: dict[str, bytes]) -> str:
    box = _validate_box(box)
    width, height = image.size
    pixels = (round(box[0] * width / 1000), round(box[1] * height / 1000),
              round(box[2] * width / 1000), round(box[3] * height / 1000))
    if pixels[0] >= pixels[2] or pixels[1] >= pixels[3]:
        raise PageError("OvisOCR3 returned a figure too small to crop")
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


def _render_page(document, index: int, saved: list, max_side: int) -> bytes:
    # Add the native saved values after OCR so an outdated widget appearance
    # cannot be read as a second, conflicting value. Flattened text is still rendered.
    return document.render(index, image_format="PNG", max_side=max_side, scale_cap=200 / 72,
                           draw_forms=not any(entry["pdf_input"] == "field" for entry in saved))


def _render_batches(document, backend, max_side, on_progress):
    """Hold at most one request's PNGs and yield each alongside its matching OCR result.

    A result is the page's text, None when the page still needs its own request, or the
    PageError the service reported for that page alone.
    """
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
            pngs = [_render_page(document, i, entries, max_side)
                    for i, entries in zip(range(start, end), saved)]
            task = backend.page_task()
            # Hosted service: a one-page batch still uses its batch route.
            if batch_size > 1 or backend.uses_items_api():
                started = monotonic()
                texts = backend.batch_pages(pngs, task)
                backend.note_batch_duration(len(pngs), monotonic() - started)
            else:
                texts = None
        except ParseError as exc:   # type(exc) keeps an outage distinguishable from a bad page
            raise type(exc)(f"{location}: {exc}") from exc
        for offset, png in enumerate(pngs):
            yield start + offset, png, task, texts[offset] if texts is not None else None, saved[offset]
        start = end


def _page_content(document, backend, index: int, task: str, result, image: Image.Image,
                  assets: dict[str, bytes]) -> tuple[str, list]:
    """Markdown and layout entries for one page: from its batch text, its regions, or its own request."""
    if isinstance(result, PageError):
        raise result
    if isinstance(result, list):
        return page_content(result, image, index, assets)
    if task == MARKDOWN_TASK and isinstance(result, str):
        text, entries = markdown_page_content(result, image, index, assets)
        from .ocr_geometry import fill_pdf_boxes
        fill_pdf_boxes(document, index, entries)
        return text, entries
    regions = structured_blocks(result) if isinstance(result, str) else backend.recognize(image)
    return page_content(regions, image, index, assets)


def _retry_page(document, backend, index: int, task: str, saved: list, max_side: int,
                truncated: bool, assets: dict[str, bytes]) -> tuple[str, list]:
    """Run the page on its own. A page whose output was cut off is rendered at half size: less
    detail often lets the model finish within the output limit. Raises PageError when still unusable."""
    png = _render_page(document, index, saved, max_side // 2 if truncated else max_side)
    results = None
    if backend.page_batch_size() > 1 or backend.uses_items_api():
        results = backend.batch_pages([png], task)
    with Image.open(io.BytesIO(png)) as rendered, rendered.convert("RGB") as image:
        return _page_content(document, backend, index, task,
                             results[0] if results is not None else None, image, assets)


def pages_label(pages: list[int]) -> str:
    """1, 2 and 12 pages as 1、2 / 1、2、3、4、5 等 12 页, for stage text and logs."""
    shown = "、".join(map(str, pages[:5]))
    return shown + (f" 等 {len(pages)} 页" if len(pages) > 5 else "")


# Written where the page's text would be, so readers and retrieval both see that the page is missing.
_FAILED_PAGE = ("> ⚠️ **本页 OCR 未完成，内容未能识别**（{reason}）。请查看原文第 {page} 页。\n"
                "> OCR did not finish this page, so its content is missing. See page {page} of the original.")


def parse_pdf(source: Path, backend: OvisBackend, *, max_side: int = 2400,
              max_pages: int = 2000, on_progress: Callable[[str], None] | None = None
              ) -> tuple[str, dict[str, str], list]:
    """Render using the app's thread-safe PDFium wrapper, then parse pages over HTTP.

    A page the service cannot finish is retried on its own and, if still unusable, marked in the
    text so the other pages are still indexed. Only service-level faults fail the document.
    """
    markdown, content_list, images = [], [], {}
    image_bytes = 0
    failed = []  # 1-based numbers of the pages that stayed unusable
    last_error = ""
    try:
        with PdfPages(source) as document:
            total = len(document)
            if not 0 < total <= max_pages:
                raise ParseError(f"PDF must contain between 1 and {max_pages} pages")
            for index, png, task, result, saved in _render_batches(document, backend, max_side, on_progress):
                assets = {}
                error = result if isinstance(result, PageError) else None
                text = entries = None
                if error is None:
                    try:
                        with Image.open(io.BytesIO(png)) as rendered, rendered.convert("RGB") as image:
                            text, entries = _page_content(document, backend, index, task, result, image, assets)
                    except PageError as exc:
                        error = exc
                    except ParseError as exc:   # type(exc) keeps an outage distinguishable from a bad page
                        raise type(exc)(f"Page {index + 1}/{total}: {exc}") from exc
                if error is not None:
                    # One bad page must not cost the document: run it alone (smaller when its output was
                    # cut off); if it is still unusable, say so where its text would be and carry on.
                    if on_progress:
                        on_progress(f"OvisOCR3：第 {index + 1} 页未完成，单独重试…")
                    assets.clear()
                    try:
                        text, entries = _retry_page(document, backend, index, task, saved, max_side,
                                                    "truncated" in str(error), assets)
                    except PageError as exc:
                        reason = html.escape(str(exc), quote=False)[:160]
                        text = _FAILED_PAGE.format(page=index + 1, reason=reason)
                        entries = [{"type": "text", "page_idx": index, "text": text,
                                    "ocr_failed": True, "ocr_error": str(exc)[:200]}]
                        failed.append(index + 1)
                        last_error = str(exc)
                    except ParseError as exc:   # type(exc) keeps an outage distinguishable from a bad page
                        raise type(exc)(f"Page {index + 1}/{total}: {exc}") from exc
                # Stored values are authoritative even when a widget's appearance is stale.
                if saved and any(entry["pdf_input"] == "field" for entry in saved):
                    # A field the sheet labels differently from its PDF name gets the printed label.
                    from .ocr_geometry import label_fields
                    try:
                        label_fields(document.text_runs(index), saved)
                    except PdfError:
                        pass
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
                if on_progress and index + 1 not in failed:
                    on_progress(f"OvisOCR3：已解析 {index + 1}/{total} 页")
    except PdfError as exc:
        raise ParseError("Cannot open PDF; it may be encrypted or damaged") from exc
    if len(failed) == total:
        raise ParseError(f"None of the {total} pages could be parsed: {last_error}")
    if on_progress:
        missing = f"，第 {pages_label(failed)} 页未完成，已标注" if failed else ""
        on_progress(f"OvisOCR3：已解析 {total - len(failed)}/{total} 页{missing}")
    return "\n\n".join(markdown), images, content_list
