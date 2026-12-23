"""Select evidence for long technical PDFs without changing OCR, indexing or page numbers."""
from io import BytesIO
import json
import logging
import re
from time import monotonic

from PIL import Image, ImageDraw, ImageFont

from . import drawing_reader, tracker_sheets
from .pdf_pages import PdfError, PdfPages
from .tracker import _LLM_SEMAPHORE

log = logging.getLogger(__name__)
timing = logging.getLogger("kb.ingestion.timing")
FRONT = 5
SIDE = 4
TILE = 240
SHEET = SIDE * SIDE
MAX_TILES = 6 * SHEET
MAX_NAMES = 64

# Search all OCR locally even if the register request only needs the cover.
IDENTITY = re.compile(
    r"(?i)\bproject\b|项目(?:名称|名|编号|号|编码)?|工程名称|标段|合同(?:编号|号|包)|"
    r"\b(?:phase|contract\s*(?:number|no\.?|id)|package\s*(?:number|no\.?|id))\b|第?[一二三四五六七八九十\d]+期")
PROTECTED = re.compile(
    r"(?i)图号|图纸|图名|图框|图签|设计单位|材料表|明细表|修订栏|报审|送审|验收|"
    r"\b(?:dwg|drawings?|title\s*block|bom|bill of materials|submittal|transmittal)\b|"
    r"\b(?:scale|rev(?:ision)?)\s*[:.#]")
IMPORTANT = re.compile(
    r"(?i)检测|检验|试验|合格证|证书|质保书|材质证明|质量证明|维护手册|操作手册|使用说明|维保|安全须知|"
    r"\b(?:inspection|certificate|test report|test result|maintenance|instructions|manual)\b")
# When a document dates the project: a date label, or a year with its month, as a title block or a cover prints it.
DATED = re.compile(
    r"(?i)\b(?:date|dated|issued?|as-built)\b|日期|开工|竣工|交付|完工|出图|"
    r"(?<!\d)(?:19|20)\d{2}\s*[-/.年]\s*\d{1,2}(?!\d)")
TITLE = re.compile(
    r"(?im)(?:^|[|｜\t])\s*(?:project(?:[ \t]+name)?|项目(?:名称|名)?|工程名称)[ \t]*[:：=|｜][ \t]*"
    r"([^|\n\r｜\t]{2,150})")
TITLE_BLOCK = re.compile(r"(?i)图签|图框|图号|dwg\.?\s*(?:no|number)|drawing\s*(?:no|number)|title\s*block|\bscale\s*[:：]")
# A page of a laboratory or a manufacturer. The project it prints is a product test, an approval or an honour.
MANUFACTURER = re.compile(
    r"(?i)检测报告|检验报告|试验报告|合格证|认证证书|荣誉证书|证书编号|test\s+report|approval\s+report|fm\s+approvals")
REPEAT = 3


def starts(index, total):
    """The first page of every section of a document's outline."""
    return {section["page"] for section in sections((index or {}).get("nodes", []), total)}


def identity_codes(pages, pattern, starts=()):
    """The project IDs a document prints as its own, uppercased and in order. An ID counts where it is the
    document's: on a cover page, on the first page of a section (a second document bound behind the first),
    on a sheet with a title block, or repeated like a header on REPEAT pages or more. What a test report, an
    approval or a certificate prints for the project of a laboratory or a manufacturer never counts."""
    where = {}
    for page, body in pages.items():
        own = page <= FRONT or page in starts or TITLE_BLOCK.search(body)
        if not own and MANUFACTURER.search(body):
            continue
        for match in pattern.finditer(body):
            code = match[1].upper()
            if re.search(r"\d", code):
                where.setdefault(code, set()).add(page)
    return sorted(code for code, seen in where.items()
                  if len(seen) >= REPEAT
                  or any(page <= FRONT or page in starts or TITLE_BLOCK.search(pages[page]) for page in seen))


def invoke(prompt, data, *, label, images=(), timeout=300):
    """Report actual service usage when available. Never log page text or model replies."""
    usage = {}
    started = monotonic()
    with _LLM_SEMAPHORE:
        result = tracker_sheets.invoke(prompt, data, images=images, label=label, timeout=timeout, usage=usage)
    timing.info("archive stage=%s pages=%d images=%d outline=%d text_chars=%d input_tokens=%s output_tokens=%s elapsed=%.2fs",
                label, len(data.get("pages", [])), len(images), len(data.get("outline", [])),
                len(prompt) + len(json.dumps(data, ensure_ascii=False)),
                usage.get("prompt_tokens", "unknown"), usage.get("completion_tokens", "unknown"),
                monotonic() - started)
    return result


def sections(nodes, total):
    """Disjoint physical page ranges. A parent never grants permission to skip its children."""
    valid = [n for n in nodes if type(n.get("page")) is int and type(n.get("end_page")) is int
             and 1 <= n["page"] <= n["end_page"] <= total and n.get("title")]
    valid.sort(key=lambda n: n["page"])
    result = []
    room = 10000
    for i, node in enumerate(valid):
        page = node["page"]
        end = min(node["end_page"], valid[i+1]["page"] - 1 if i+1 < len(valid) else total)
        if page > end:
            continue
        title = " ".join(node["title"].split())[:140]
        room -= len(title) + 55
        if room < 0:
            break
        result.append({"id": node["id"], "title": title, "page": page, "end": end})
    return result


def excerpt(text, limit, anchor=""):
    """Keep head and tail, preferring a project label in the middle over arbitrary truncation."""
    if len(text) <= limit:
        return text
    if limit < 80:
        return text[:limit]
    split = "\n…\n"
    start = text.casefold().find(anchor.casefold()) if anchor else -1
    if start < 0:
        found = IDENTITY.search(text) or DATED.search(text) or PROTECTED.search(text) or IMPORTANT.search(text)
        start = found.start() if found else -1
    tail = (limit - len(split)) // 3
    head = limit - len(split) - tail
    if 0 <= start < len(text) - tail and start + max(120, len(anchor)) > head:
        width = min(limit // 2, max(240, len(anchor) + 80))
        left = max(0, start - 40)
        room = limit - width - 2 * len(split)
        end = room // 3
        return split.join((text[:room-end], text[left:left+width], text[-end:]))
    return text[:head] + split + text[-tail:]


def mentions(pages, decisions=()):
    """Distinct source-backed names with a physical witness page for each, across batches."""
    found = {}

    def add(name, page):
        name = " ".join(name.split())[:150]
        if name and len(found) < MAX_NAMES:
            found.setdefault(name.casefold(), {"name": name, "page": page})

    for page, body in pages.items():
        for match in TITLE.finditer(body):
            add(match[1], page)
    for reply in decisions:
        name = reply.get("project")
        if not isinstance(name, str) or not name.strip():
            continue
        for row in reply.get("pages", []):
            page = row.get("page") if isinstance(row, dict) else None
            if type(page) is int and name.casefold() in pages.get(page, "").casefold():
                add(name, page)
                break
    return list(found.values())


def _sheet(pdf, numbers):
    rows = (len(numbers) + SIDE - 1) // SIDE
    canvas = Image.new("RGB", (TILE * min(SIDE, len(numbers)), (TILE + 24) * rows), "white")
    pen = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=18)
    for i, number in enumerate(numbers):
        x, y = (i % SIDE) * TILE, (i // SIDE) * (TILE + 24)
        pen.rectangle((x, y, x+TILE-1, y+23), fill="#102a43")
        pen.text((x+6, y+2), str(number), fill="white", font=font)
        with Image.open(BytesIO(pdf.render(number-1, image_format="PNG", max_side=TILE))) as thumb:
            thumb.thumbnail((TILE, TILE))
            canvas.paste(thumb, (x + (TILE-thumb.width)//2, y + 24 + (TILE-thumb.height)//2))
    return drawing_reader.jpeg(canvas, max(canvas.size))


def images(doc, pages, outline, *, requested=()):
    """Attach a legible cover or requested originals. Only unindexed scans need contact sheets."""
    if not pages:
        return []
    images = []
    try:
        if doc.file_type == "image":
            with doc.file.open("rb") as stream:
                return [("1", drawing_reader.jpeg(drawing_reader.open_image(stream), 1250))]
        if doc.file_type != "pdf":
            return []
        with PdfPages(doc.file.path) as pdf:
            originals = requested or [p for p in pages if p <= FRONT and len(pages[p].strip()) < 180][:2]
            for n in originals:
                raw = pdf.render(n-1, image_format="PNG", max_side=1300)
                images.append((str(n), drawing_reader.jpeg(drawing_reader.open_image(BytesIO(raw)), 1300)))
            if requested:
                return images
            # The directory is enough to request a specific section. Don't render its attachments.
            covered = set()
            for section in outline:
                if section["page"] > FRONT or len(outline) > 1:
                    covered.update(range(section["page"], section["end"] + 1))
            scans = [n for n, text in pages.items() if n not in originals and len(text.strip()) < 180
                     and (n <= FRONT or n not in covered)]
            if len(scans) > MAX_TILES:
                scans = [scans[round(i*(len(scans)-1)/(MAX_TILES-1))] for i in range(MAX_TILES)]
            for i in range(0, len(scans), SHEET):
                group = scans[i:i+SHEET]
                images.append(("thumbnails " + ", ".join(map(str, group)), _sheet(pdf, group)))
    except (PdfError, OSError, IndexError, ValueError):
        log.warning("Archive preview unavailable for %s, using available evidence", doc.pk, exc_info=True)
    return images
