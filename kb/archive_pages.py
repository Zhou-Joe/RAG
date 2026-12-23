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
SIDE = 4
TILE = 240
SHEET = SIDE * SIDE
MAX_TILES = 6 * SHEET
MAX_NAMES = 64

# Search all OCR locally even if the register request only needs the cover.
PROJECT_CODE = re.compile(
    r"(?i)(?:\bproject\s*(?:n[o0](?![a-z])\.?|(?:number|id|code)(?![a-z]))|项目(?:编号|号|编码))"
    r"\s*[:：#=]?\s*((?:[A-Z]{1,12}[ \t]+(?=[0-9]))?[A-Z0-9][A-Z0-9./_–—-]{1,59})(?![A-Z0-9./_-])")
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
# A supplier's own report, certificate or past work can have a perfectly valid
# project number. Its position, repetition and drawing references don't make it ours.
MANUFACTURER = re.compile(
    r"(?i)检测报告|检验报告|试验报告|合格证|认证证书|荣誉证书|证书编号|资质证书|产品认证|"
    r"(?:供应商|厂家|厂商|制造商|企业|公司)(?:介绍|简介|资质|能力|实力|业绩|案例)|"
    r"(?:工程|项目|供货|过往|主要|类似)(?:业绩|案例|经验)|产品(?:介绍|样本|目录|手册)|"
    r"\b(?:test|approval|inspection)\s+reports?\b|fm\s+approvals|\bcertificates?\b|"
    r"\b(?:vendor|supplier|manufacturer|company|corporate)\s+(?:capabilit\w*|profile|qualifications?|references?|experience|portfolio)|"
    r"\b(?:reference|past|previous|sample|representative|completed)\s+projects?\b|"
    r"\bproject\s+(?:references|portfolio|experience)|\b(?:product|supplier)\s+(?:catalog\w*|brochures?|literature)")
PRIMARY = re.compile(r"(?i)\b(?:submittal|transmittal|cover sheet)\b|报审表|送审表|报审单|报验单")
ATTACHMENTS = re.compile(r"(?i)^(?:attachments?|enclosures?|contents|index|附件(?:清单)?|附录|附表|目录|随附资料)\s*[:：]")
CATALOG = re.compile(r"(?i)产品(?:介绍|样本|目录|手册)|\b(?:product|supplier)\s+(?:catalog\w*|brochures?|literature)")
EXAMPLE = re.compile(
    r"(?i)示例|样例|案例|样图|业绩|过往|以往|此前|历史项目|"
    r"\b(?:examples?|samples?|previous|past|former|prior|illustrative|typical|reference projects?)\b")
REPORT = re.compile(r"(?i)报告|合格证|证书|证明书|\b(?:reports?|certificates?)\b")
PARAMETER = re.compile(
    r"(?i)合同号|合同编号|标段|工程地点|施工地点|建设单位|业主|总包|承包商|"
    r"\b(?:contract|package)\s*(?:number|no\.?|id)\s+|"
    r"\b(?:contract|package|site|location|client|owner|contractor)\s*(?:number|no\.?|id|name)?\s*[:：#]")


def role(body):
    """The strongest project context on a page, independently of page order."""
    if PRIMARY.search(body):
        return "submittal"
    if TITLE_BLOCK.search(body):
        return "drawing"
    if TITLE.search(body):
        return "project_name"
    if PARAMETER.search(body):
        return "project_details"
    return ""


def _reference_heading(line, *, outlined=False):
    """A sentence mentioning an attachment doesn't start a new section."""
    title = line.lstrip(" \t#*")
    match = MANUFACTURER.search(title)
    if not match or PRIMARY.search(title) or ATTACHMENTS.match(title):
        return False
    if outlined or line.lstrip().startswith("#"):
        return True
    if len(title) > 120 or re.search(r"[。！？!?;；]|\.\s*$", title):
        return False
    # Plain OCR headings often have a short qualifier ("Material certificate").
    # A mention in running text or a field value should leave the whole form intact.
    return bool(re.fullmatch(r"(?i)[\d.\s、-]*(?:(?:material|product|quality|mill|test|generic|type|factory|"
                             r"laboratory|third.party)\s+|产品|材料|质量|出厂|型式|第三方)*", title[:match.start()]))


def filing_pages(pages, index=None, *, catalog_drawings=None):
    """Keep physical pages for filing separately from the complete searchable OCR."""
    total = max(pages, default=0)
    references, catalogs, reports = set(), set(), set()
    boundaries = {n.get("page") for n in (index or {}).get("nodes", [])}
    for node in (index or {}).get("nodes", []):
        title, start, end = node.get("title", ""), node.get("page"), node.get("end_page")
        if not (start and end and _reference_heading(title, outlined=True)):
            continue
        section = range(start, min(end, total) + 1)
        # Example drawings can have fully populated title blocks, including a
        # real project number. Keep the parent section through nested headings.
        if CATALOG.search(title) and not EXAMPLE.search(pages.get(start, "")):
            catalogs.update(section)
        else:
            references.update(section)
        if REPORT.search(title):
            reports.update(section)

    evidence, details = {}, {}
    plain_catalog = False
    for number, body in sorted(pages.items()):
        if number in boundaries or PRIMARY.search(body):
            plain_catalog = False
        heading = next((m for m in re.finditer(r"(?m)^[^\n]+", body) if _reference_heading(m[0])), None)
        if heading:
            # Legacy plain OCR can have the heading without a directory node.
            plain_catalog = number not in boundaries and bool(CATALOG.search(heading[0]))
            before = body[:heading.start()]
            if role(before) or PROJECT_CODE.search(before):
                evidence[number] = before
                continue
            # A form can also follow the attachment on the same physical page.
            form = next((m for m in re.finditer(r"(?m)^[^\n]+", body) if PRIMARY.search(m[0])), None)
            if form:
                evidence[number] = body[form.start():]
                continue
        elif PRIMARY.search(body):
            evidence[number] = body
            continue
        elif number not in references and (number in catalogs or plain_catalog) and IDENTITY.search(body):
            # A loose outline can run into real drawings or a later contract.
            # Keep the drawing for the model, but never let its ID force a link.
            if catalog_drawings is not None and TITLE_BLOCK.search(body) and not EXAMPLE.search(body):
                catalog_drawings.add(number)
                evidence[number] = body
            elif PARAMETER.search(body) and not (PROJECT_CODE.search(body) or TITLE.search(body)):
                evidence[number] = body
            continue
        elif number not in references or (body.strip() and not IDENTITY.search(body) and not PARAMETER.search(body)):
            evidence[number] = body
            continue
        if number in reports or heading and REPORT.search(heading[0]):
            # In a standalone certificate the laboratory ID has no authority,
            # but contract and site details can still identify the customer.
            kept = [PROJECT_CODE.sub("", line) for line in body.splitlines() if PARAMETER.search(line)]
            if kept:
                details[number] = "\n".join(kept)
    if not any(role(body) or PROJECT_CODE.search(body) for body in evidence.values()):
        evidence.update(details)
    return evidence


def identity_codes(pages, pattern, *, catalog_drawings=()):
    """Group labels by spelling, keeping a contextual witness instead of counting repetitions."""
    from .archive_matching import code_key
    evidence = {}
    priority = {"reference": 0, "catalog_drawing": 0, "": 1, "project_name": 2, "project_details": 2,
                "drawing": 3, "submittal": 3}
    for page, body in pages.items():
        for match in pattern.finditer(body):
            code = match[1].upper()
            if re.search(r"\d", code):
                key = code_key(code)
                line = body[body.rfind("\n", 0, match.start()) + 1:match.start()]
                context = "reference" if EXAMPLE.search(line) else role(body)
                if page in catalog_drawings:
                    context = "catalog_drawing"
                if key not in evidence or priority[context] > priority[evidence[key]["context"]]:
                    evidence[key] = {"code": code, "page": page, "context": context}
    return {v["code"]: v for v in evidence.values()}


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
        found = IDENTITY.search(text) or PARAMETER.search(text) or PROTECTED.search(text) or DATED.search(text) or IMPORTANT.search(text)
        start = found.start() if found else -1
    tail = (limit - len(split)) // 3
    head = limit - len(split) - tail
    if 0 <= start < head and (date := DATED.search(text, head, len(text) - tail)):
        start = date.start()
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
            starts = {s["page"] for s in outline if role(s["title"])}
            sparse = [p for p, text in pages.items() if len(text.strip()) < 180]
            ranked = sorted(sparse, key=lambda p: (not (role(pages[p]) or p in starts), p))
            originals = requested or ranked[:2]
            for n in originals:
                raw = pdf.render(n-1, image_format="PNG", max_side=1300)
                images.append((str(n), drawing_reader.jpeg(drawing_reader.open_image(BytesIO(raw)), 1300)))
            if requested:
                return images
            # The directory is enough to request a specific section. Don't render its attachments.
            covered = set()
            for section in outline:
                if len(outline) > 1:
                    covered.update(range(section["page"], section["end"] + 1))
            scans = [n for n in sparse if n not in originals and (n not in covered or n in starts)]
            if len(scans) > MAX_TILES:
                scans = [scans[round(i*(len(scans)-1)/(MAX_TILES-1))] for i in range(MAX_TILES)]
            for i in range(0, len(scans), SHEET):
                group = scans[i:i+SHEET]
                images.append(("thumbnails " + ", ".join(map(str, group)), _sheet(pdf, group)))
    except (PdfError, OSError, IndexError, ValueError):
        log.warning("Archive preview unavailable for %s, using available evidence", doc.pk, exc_info=True)
    return images
