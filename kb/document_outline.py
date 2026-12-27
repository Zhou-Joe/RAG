"""A versioned directory of sections and their original, bounded passages.

Physical page numbers are one-based. Material without a known physical page
keeps a null page and can still be cited by its text.
"""
from collections import defaultdict
from functools import lru_cache
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from django.db import DatabaseError

from .document_cleanup import document_work
from .pdf_pages import PdfError, PdfPages
from .provenance import _meta_dir, load_content_list

log = logging.getLogger(__name__)
PASSAGE_SIZE = 1600
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)(?:\s+#+)?$")
_NUMBERED = re.compile(r"^(?:第[一二三四五六七八九十百\d]+[章节篇]|(?:chapter|appendix)\s+[\w.-]+\b|\d+(?:\.\d+)+\s+\D)", re.I)
_GENERIC = re.compile(r"^(?:page\s*\d+|第?\s*\d+\s*页|\d+)$", re.I)


def _file_path(doc):
    if doc.file_type == "pdf" and doc.file:
        try:
            return Path(doc.file.path)
        except (ValueError, NotImplementedError):
            pass
    return None


def _stamp(path):
    try:
        stat = path.stat() if path else None
        return (stat.st_size, stat.st_mtime_ns) if stat else ()
    except OSError:
        return ()


def index_revision(doc):
    files = (_stamp(_file_path(doc)), _stamp(_meta_dir(doc.pk) / "content_list.json"))
    digest = sha256(repr(("outline-v2", files)).encode())
    digest.update((doc.md_content or "").encode())
    return digest.hexdigest()[:32]


def _block_text(block):
    kind = block.get("type")
    if kind == "page_number":
        return ""
    if kind == "table":
        from .pipeline import _md_for_embedding
        body = block.get("table_body") or block.get("html") or block.get("text") or ""
        return _md_for_embedding(body) if isinstance(body, str) else ""
    if kind in ("chart", "image"):
        caption = block.get("img_caption") or block.get("chart_caption") or []
        return caption if isinstance(caption, str) else " ".join(str(c) for c in caption)
    if kind == "list" and not block.get("text"):
        return "\n".join(str(x.get("text", "") if isinstance(x, dict) else x) for x in block.get("list_items") or [])
    return str(block.get("text") or "")


def _inputs(doc, blocks):
    by_page = defaultdict(list)
    if doc.file_type == "pdf":
        for idx, block in enumerate(blocks or []):
            if not isinstance(block, dict):
                continue
            page = block.get("page_idx")
            if type(page) is int and 0 <= page < 100000:
                by_page[page + 1].append((_block_text(block), idx, block.get("text_level")))
    marks = []
    path = _file_path(doc)
    if path and path.is_file():
        try:
            with PdfPages(path) as pdf:
                count = len(pdf)
                marks = pdf.bookmarks()
                by_page = {p: by_page[p] if any(t.strip() for t, _, _ in by_page[p])
                           else [(pdf.page_text(p - 1), None, None)] for p in range(1, count + 1)}
        except (OSError, PdfError):
            log.info("PDF outline unavailable for %s", doc.pk)
    if by_page and (marks or not doc.md_content or any(t.strip() for rows in by_page.values() for t, _, _ in rows)):
        return sorted(by_page.items()), marks
    return [(None, [(doc.md_content or "", None, None)])], []


def _pieces(inputs):
    units, headings = [], []
    fence = ""
    for page, rows in inputs:
        unit = None
        for raw, block, explicit_level in rows:
            for line in raw.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                marker = re.match(r"^(`{3,}|~{3,})", stripped)
                inside = bool(fence)
                if marker:
                    token = marker[1]
                    if not fence:
                        fence = token
                    elif token.startswith(fence) and not stripped[len(token):].strip():
                        fence = ""
                heading = None if inside or marker else _HEADING.match(stripped)
                title = heading[2].strip() if heading else stripped
                level = len(heading[1]) if heading else 0
                if not inside and not marker and not level and len(title) <= 130:
                    if type(explicit_level) is int and 1 <= explicit_level <= 6:
                        level = explicit_level
                    elif _NUMBERED.match(title):
                        level = min(6, len(title.split(maxsplit=1)[0].strip(".").split("."))) if title[0].isdigit() else 1
                explicit_level = None
                if level:
                    headings.append({"title": title[:240], "level": level, "unit": len(units), "block": block})
                    unit = None
                for start in range(0, len(line), PASSAGE_SIZE):
                    part = line[start:start + PASSAGE_SIZE]
                    if unit is None or len(unit["text"]) + len(part) + 1 > PASSAGE_SIZE:
                        unit = {"page": page, "text": "", "blocks": []}
                        units.append(unit)
                    if unit["text"]:
                        unit["text"] += "\n"
                    offset = len(unit["text"])
                    unit["text"] += part
                    if block is not None:
                        if unit["blocks"] and unit["blocks"][-1][2] == block:
                            unit["blocks"][-1][1] = len(unit["text"])
                        else:
                            unit["blocks"].append([offset, len(unit["text"]), block])
        if unit is None and page is not None:
            units.append({"page": page, "text": "", "blocks": []})
    return units, headings


def _outline(units, headings, bookmarks):
    first = {}
    for i, unit in enumerate(units):
        first.setdefault(unit["page"], i)
    def title_key(title):
        return "".join(title.casefold().split())
    by_title = {(units[h["unit"]]["page"], title_key(h["title"])): h for h in headings}
    good, seen, previous = [], set(), 0
    for page, level, title in bookmarks:
        key = (page, title_key(title))
        if page not in first or page < previous or not title.strip() or _GENERIC.fullmatch(title.strip()) or key in seen:
            continue
        seen.add(key)
        previous = page
        match = by_title.get(key)
        good.append(dict(match or {"title": title[:240], "unit": first[page], "block": None},
                         level=level, bookmark=True))
    # Repeated labels on successive pages are usually headers or a file export's page labels.
    if len(good) > 3 and len({title_key(b["title"]) for b in good}) <= len(good) // 3:
        good, seen = [], set()
    merged = [*good, *(h for h in headings if (units[h["unit"]]["page"], title_key(h["title"])) not in seen)]
    merged.sort(key=lambda h: h["unit"])
    stack, bookmark_level = [], 0
    for i, h in enumerate(merged):
        if h.pop("bookmark", False):
            bookmark_level = h["level"]
        elif bookmark_level:
            h["level"] = max(h["level"], bookmark_level + 1)
        while stack and stack[-1]["level"] >= h["level"]:
            node = stack.pop()
            node["last"] = max(node["unit"], h["unit"] - 1)
        h.update(id=f"s{i+1}", last=len(units)-1, page=units[h["unit"]]["page"],
                 depth=len(stack) + 1)
        stack.append(h)
    for h in merged:
        h["end_page"] = units[h["last"]]["page"]
        h["indent"] = "　" * min(h["depth"] - 1, 6)
    return merged


@lru_cache(maxsize=6)
def _read_small_index(path, revision):
    # Private document access is checked by callers. Only ~18 MiB of serialized
    # indexes can enter this process-local cache; keys change on re-OCR or edits.
    index = json.loads(path.read_text(encoding="utf-8"))
    if index.get("revision") != revision:
        raise ValueError("Outdated outline cache")
    return index


def document_index(doc, *, blocks=None):
    revision = index_revision(doc)
    path = _meta_dir(doc.pk) / "outline.json"
    try:
        cached = (_read_small_index(path, revision) if path.stat().st_size <= 3 * 1024 * 1024
                  else json.loads(path.read_text(encoding="utf-8")))
        if cached.get("revision") == revision:
            return cached
    except (OSError, ValueError, AttributeError):
        pass
    inputs, marks = _inputs(doc, blocks if blocks is not None else load_content_list(doc.pk))
    units, headings = _pieces(inputs)
    result = {"revision": revision, "units": units, "nodes": _outline(units, headings, marks)}
    if not doc.pk or getattr(getattr(doc, "_state", None), "adding", True):
        return result
    try:
        # Never recreate a deleted document's directory from a stale reader.
        # The cache is optional, so don't wait behind an active OCR writer.
        with document_work(doc.pk, blocking=False) as live:
            if live:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
                try:
                    with tmp:
                        json.dump(result, tmp, ensure_ascii=False, separators=(",", ":"))
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
    except (OSError, DatabaseError, ValueError):
        log.warning("Could not cache the outline for %s", doc.pk, exc_info=True)
    return result


def discard_index(doc_id):
    path = _meta_dir(doc_id) / "outline.json"
    if path.exists():
        path.unlink(missing_ok=True)
        _read_small_index.cache_clear()


def passage_source(index, unit_no, quote=""):
    unit = index["units"][unit_no]
    offset = unit["text"].find(quote) if quote and unit["text"].count(quote) == 1 else -1
    block = next((b for start, end, b in unit["blocks"] if start <= offset < end), None)
    return {"revision": index["revision"], "unit": unit_no, "page": unit["page"], "block": block}


def passage_current(doc, source, text=None, index=None):
    if not isinstance(source, dict) or source.get("revision") != index_revision(doc):
        return False
    index = index if index is not None else document_index(doc)
    number = source.get("unit")
    if type(number) is not int or not 0 <= number < len(index["units"]):
        return False
    unit = index["units"][number]
    if source.get("block") is not None and not any(b == source["block"] for _, _, b in unit["blocks"]):
        return False
    quote = source.get("quote", "")
    return (unit["page"] == source.get("page") and (text is None or text == unit["text"])
            and isinstance(quote, str) and quote in unit["text"])


def reader_target(index, params):
    """Resolve a saved citation against this version before exposing a block or page."""
    if "passage" not in params:
        return None
    raw = params.get("passage", "")
    if (index["revision"] != params.get("v") or not re.fullmatch(r"[0-9]{1,9}", raw)
            or int(raw) >= len(index["units"])):
        return {"stale": True}
    unit = index["units"][int(raw)]
    quote = params.get("h", "")[:160]
    block = params.get("block", "")
    block = int(block) if re.fullmatch(r"[0-9]{1,9}", block) else None
    if not any(idx == block for _, _, idx in unit["blocks"]):
        block = None
    return {"page": unit["page"], "block": block, "quote": quote if quote in unit["text"] else "",
            "sample": unit["text"].strip()[:50]}


def source_query(source):
    from urllib.parse import urlencode
    args = {"passage": source["unit"], "v": source["revision"]}
    if source.get("block") is not None:
        args["block"] = source["block"]
    if source.get("quote"):
        args["h"] = source["quote"][:160]
    return urlencode(args)
