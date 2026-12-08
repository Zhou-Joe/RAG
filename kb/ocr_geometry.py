"""Recover measured source rectangles for OCR blocks that only have a page number."""
from collections import Counter, defaultdict
from difflib import SequenceMatcher
import html
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
import unicodedata

from .pdf_pages import PdfError, PdfPages
from .provenance import _meta_dir, load_content_list, valid_bbox

_page_locks = [threading.Lock() for _ in range(64)]


def layout_revision(doc_id, pdf_path):
    """Invalidate derived positions when either the PDF or its saved OCR changes."""
    try:
        pdf = Path(pdf_path).stat()
        layout = (_meta_dir(doc_id) / "content_list.json").stat()
    except OSError:
        return ""
    version = (pdf.st_size, pdf.st_mtime_ns, layout.st_size, layout.st_mtime_ns)
    return hashlib.sha256(repr(version).encode()).hexdigest()


def _cache_path(doc_id, page):
    return _meta_dir(doc_id) / "page_boxes" / f"{page}.json"


def cached_boxes(doc_id, page, revision):
    try:
        value = json.loads(_cache_path(doc_id, page).read_text(encoding="utf-8"))
        if value["revision"] == revision and isinstance(value["boxes"], dict):
            return {k: b for k, b in value["boxes"].items() if valid_bbox(b)}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def cache_boxes(doc_id, page, revision, boxes):
    path = _cache_path(doc_id, page)
    path.parent.mkdir(parents=True, exist_ok=True)
    output = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with output:
            json.dump({"revision": revision, "boxes": boxes}, output)
        os.replace(output.name, path)
    finally:
        Path(output.name).unlink(missing_ok=True)


def block_label(block):
    text = block.get("table_body") if block.get("type") == "table" else block.get("text")
    text = html.unescape(re.sub(r"</?[A-Za-z][^>]*>", "", text or ""))
    text = re.sub(r"^\s*(?:#{1,6}\s+|[-*+]\s+)", "", text)
    return text.replace("**", "").replace("__", "").strip()


def pages_missing_boxes(blocks):
    pages = defaultdict(list)
    for block in blocks:
        if (isinstance(block, dict) and block.get("type") in ("text", "table", "equation")
                and type(block.get("page_idx")) is int and block["page_idx"] >= 0 and block_label(block)):
            pages[block["page_idx"]].append(block)
    return {page: items for page, items in pages.items() if any(not valid_bbox(b.get("bbox")) for b in items)}


def fill_pdf_boxes(pdf, page_index, blocks):
    missing = [b for b in blocks if b.get("type") in ("text", "table", "equation")
               and not valid_bbox(b.get("bbox")) and block_label(b)]
    if not missing:
        return
    labels = [block_label(b) for b in missing]
    counts = Counter(block_label(b) for b in blocks)
    try:
        boxes = pdf.text_boxes(page_index, labels)
    except (PdfError, IndexError):
        return
    for block, box, label in zip(missing, boxes, labels, strict=True):
        if box and counts[label] == 1:
            block["bbox"] = box


def _printed_label(field, runs):
    """The label printed for a form field: on its line to the left, else just above, else just below."""
    height = field[3] - field[1]
    classes = [], [], []
    for text, box in runs:
        horizontal = max(field[0] - box[2], box[0] - field[2], 0)
        vertical = max(field[1] - box[3], box[1] - field[3], 0)
        if not horizontal and not vertical:
            continue  # the field's own visible value
        overlap = min(field[2], box[2]) - max(field[0], box[0])
        stacked = vertical <= height * 2 and overlap >= 0.5 * min(box[2] - box[0], field[2] - field[0])
        if box[2] <= field[0] + height / 2 and vertical <= height / 2 and horizontal <= height * 4:
            classes[0].append((math.hypot(horizontal, vertical), text))
        elif stacked and box[3] <= field[1] + height / 2:
            classes[1].append((vertical, text))
        elif stacked and box[1] >= field[3] - height / 2:
            classes[2].append((vertical, text))
    for candidates in classes:
        if candidates:
            return min(candidates)[1]
    return ""


def label_fields(runs, entries):
    """Name a saved form field after the label printed beside it when the PDF's own name for the
    field is printed nowhere on the page.

    CAD title blocks call their fields "Approval", "DWG_NO", … while the sheet says REV, DWG NO.
    A field is left alone when its name is printed as it stands. The PDF name stays in brackets,
    so searches and tracker fields that use it still match.
    Only the text layer is trusted here: a scanned page keeps its field names.
    """
    printed = {_signature(text) for text, _ in runs}
    labels = [(text, box) for text, box in runs
              if len(text) <= 40 and any(c.isalpha() for c in text) and not any(c.isdigit() for c in text)]
    for entry in entries:
        if entry.get("pdf_input") != "field" or not valid_bbox(entry.get("bbox")):
            continue
        name, colon, value = entry["text"].partition("：")
        key = _signature(name)
        if not colon or len(key) >= 2 and key in printed:
            continue
        label = _printed_label(entry["bbox"], labels)
        if label:
            entry["text"] = f"{label}：{value}（PDF 字段名 {name}）"


def _signature(text):
    text = unicodedata.normalize("NFKC", text.replace(r"\n", " ")).casefold()
    return "".join(c for c in text if c.isalnum() or c in ".+-")


def _field_label(text):
    label, colon, _ = unicodedata.normalize("NFKC", text).partition(":")
    key = _signature(label)
    return key if colon and 2 <= len(key) <= 32 else ""


def fill_layout_boxes(blocks, regions):
    """Align both readings of a single page, preserving the saved Markdown.

    A Markdown table can reappear as several OCR paragraphs, or several short
    lines as one region. Matching characters retain the actual region they
    came from. Repeated labels require corroboration from reading order.
    """
    originals = [b for b in blocks if b.get("type") in ("text", "table", "equation") and block_label(b)]
    regions = [r for r in regions if valid_bbox(r.get("bbox"))
               and r["category"] not in ("chart", "image", "header_image", "footer_image")
               and _signature(block_label({"text": r["content"]}))]
    if not originals or not regions:
        return
    labels = [block_label(b) for b in originals]
    keys = [_signature(label) for label in labels]
    fields = [_field_label(label) for label in labels]
    reference_labels = [block_label({"text": r["content"]}) for r in regions]
    reference_keys = [_signature(label) for label in reference_labels]
    reference_fields = [_field_label(label) for label in reference_labels]
    owners = [i for i, key in enumerate(reference_keys) for _ in key]
    matching = SequenceMatcher(None, "".join(keys), "".join(reference_keys), autojunk=False)
    positions = {a+i: owners[b+i] for a, b, length in matching.get_matching_blocks() for i in range(length)}
    counts, field_counts = Counter(keys), Counter(fields)
    start = 0
    for block, key, field in zip(originals, keys, fields, strict=True):
        end = start + len(key)
        matched = [positions[i] for i in range(start, end) if i in positions]
        start = end
        if not key or valid_bbox(block.get("bbox")):
            continue
        group = set(matched)
        compatible = [i for i, r in enumerate(regions) if (r["category"] == "table") == (block["type"] == "table")]
        exact = [i for i in compatible if reference_keys[i] == key]
        if len(exact) == 1 and counts[key] == 1:
            block["bbox"] = regions[exact[0]]["bbox"]
            continue
        if len(group) == 1 and len(matched) == len(key) and group.issubset(exact) and len(exact) == counts[key]:
            block["bbox"] = regions[matched[0]]["bbox"]
            continue
        contained = [i for i in compatible if key in reference_keys[i]]
        if len(contained) == 1 and (len(key) >= 3 and counts[key] == 1
                or len(key) >= 2 and len(matched) == len(key) and group == set(contained)):
            block["bbox"] = regions[contained[0]]["bbox"]
            continue
        if field and block["type"] == "text":
            # A distinctive printed field label still locates a field whose
            # handwritten value was transcribed differently in the two reads.
            candidates = [i for i in compatible if reference_fields[i] == field]
            if (len(candidates) == field_counts[field] and len(group) == 1 and group.issubset(candidates)
                    and len(matched) >= len(field)):
                block["bbox"] = regions[matched[0]]["bbox"]
                continue
        if len(key) < 4 or len(matched) < 0.85 * len(key):
            continue
        if not group or max(group) - min(group) + 1 != len(group):
            continue
        boxes = [regions[i]["bbox"] for i in group]
        block["bbox"] = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                         max(b[2] for b in boxes), max(b[3] for b in boxes)]


def resolve_page_boxes(doc_id, pdf_path, page, revision):
    """Resolve a clicked page once. The cache contains only block indices and rectangles."""
    from .ocr_client import page_regions
    with _page_locks[hash((str(doc_id), page)) % len(_page_locks)]:
        if not revision or layout_revision(doc_id, pdf_path) != revision:
            raise ValueError("Source changed")
        cached = cached_boxes(doc_id, page, revision)
        if cached is not None:
            return cached
        blocks = load_content_list(doc_id) or []
        selected = {str(i): b for i, b in enumerate(blocks) if isinstance(b, dict)
                    and b.get("page_idx") == page and b.get("type") in ("text", "table", "equation")
                    and block_label(b)}
        items = list(selected.values())
        with PdfPages(pdf_path) as pdf:
            if page < 0 or page >= len(pdf):
                raise IndexError(page)
            fill_pdf_boxes(pdf, page, items)
            needed = any(not valid_bbox(b.get("bbox")) for b in items)
            if needed:
                png = pdf.render(page, image_format="PNG", max_side=2400, scale_cap=200 / 72)
        if needed:
            fill_layout_boxes(items, page_regions(png))
        boxes = {i: b["bbox"] for i, b in selected.items() if valid_bbox(b.get("bbox"))}
        if layout_revision(doc_id, pdf_path) != revision:
            raise ValueError("Source changed")
        cache_boxes(doc_id, page, revision, boxes)
        return boxes
