"""文档查看页的左右对照：在正文 HTML 里标出每个版面块所在的原文页。

数据来自入库时保存的 content_list，每块带 page_idx，已有的 bbox 按 0–1000 归一化。
定位办法和 chunk 溯源（kb/provenance.py）一样：块的文字只留字母数字和汉字，
在 HTML 的可见文字里按文档顺序查找。命中处插一个空的 <span class="doc-pg">，
data-page 是 0 基页码、data-bbox 是版面框；文字块放在所在段落/单元格的开头，
表格放在第一个单元格的开头，图片按文件名放在 <img> 前面。
前端（static/js/doc_pages.js）取阅读位置前面最近的锚点，右侧翻到那一页并框出位置。

定位不到的块跳过，不影响其余块；没有 content_list 的文档原样返回。
锚点按正文内容缓存在 doc_meta 下，重复打开不再重算。
"""
from __future__ import annotations

import hashlib
import html as html_mod
import json
import logging
import re
from html.parser import HTMLParser

from .provenance import _MIN_SIG, _SIG_RE, _SKIP_TYPES, _meta_dir, valid_bbox

logger = logging.getLogger(__name__)

_HEAD = 48  # 每块只拿开头这么多签名字符去找：够区分，又不会被块内后段的识别差异带偏
_SHORT_REACH = 120  # 太短的块（「目录」「范围」）只在上一块结尾前后这么多字符内找
_ANCHOR_FORMAT = 3
# 这些元素里的文字不是正文
_SKIP_TAGS = {"script", "style", "noscript", "template", "textarea", "select", "title"}
_VOID_TAGS = {"img", "br", "hr", "input", "meta", "link", "col", "wbr", "source", "area", "base", "embed", "param", "track"}
# 文字块最近的这类祖先：锚点放在它的起始标签之后，点段落开头的序号、项目符号也算点到这一块
_BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "blockquote", "pre",
               "figcaption", "dt", "dd", "caption", "summary"}
_SIG_RUN = re.compile(r"[0-9a-z\u4e00-\u9fff]+")
_TAG = re.compile(r"<[^>]+>")
_CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.IGNORECASE | re.DOTALL)
_CELL_TAG = re.compile(r"<t[dh]\b[^>]*>", re.IGNORECASE)
_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_RULE_ROW = re.compile(r"[\s|:\-]+")


class _VisibleText(HTMLParser):
    """正文 HTML 的可见文字片段和 <img>：各记起点在 HTML 里的下标。

    handle_data / handle_starttag 被调用时 getpos() 给的是该片段的起点
    （解析器在处理完一个片段后才把位置推进到它的末尾）。
    """

    def __init__(self, source: str):
        # 单独记录字符实体，使同段第二个锚点也能插到原始 HTML 的字符边界上。
        super().__init__(convert_charrefs=False)
        self._starts = [0] + [match.end() for match in re.finditer("\n", source)]
        # (文字起点, 文字, 所在块起始标签之后的下标, 所在表格起始标签之后的下标，没有表格是 -1)
        self.runs: list[tuple[int, str, int, int]] = []
        self.images: list[tuple[int, str]] = []      # (<img 起点, src)
        self._open: list[tuple[str, int]] = []
        self._skipping = 0

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._starts[line - 1] + column

    def handle_starttag(self, tag, attrs):
        start = self._offset()
        if tag in _SKIP_TAGS:
            self._skipping += 1
        if tag == "img":
            self.images.append((start, dict(attrs).get("src") or ""))
        if tag not in _VOID_TAGS:
            # 锚点放在起始标签之后（元素里面）：<td>、<li> 里面才是合法的块内位置
            self._open.append((tag, start + len(self.get_starttag_text() or "")))

    def handle_startendtag(self, tag, attrs):
        if tag == "img":
            self.images.append((self._offset(), dict(attrs).get("src") or ""))

    def handle_endtag(self, tag):
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                break
        if tag in _SKIP_TAGS and self._skipping:
            self._skipping -= 1

    def handle_data(self, data):
        if self._skipping or not data.strip():
            return
        here = self._offset()
        block = next((start for tag, start in reversed(self._open) if tag in _BLOCK_TAGS), here)
        table = next((start for tag, start in reversed(self._open) if tag == "table"), -1)
        self.runs.append((here, data, block, table))

    def handle_entityref(self, name):
        self.handle_data(html_mod.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(html_mod.unescape(f"&#{name};"))


def _run_signature(text: str) -> tuple[str, list[int]]:
    """一段文字的签名，以及每个签名字符在这段文字里的下标。"""
    lowered = text.lower()
    if len(lowered) == len(text):
        signature, positions = [], []
        for match in _SIG_RUN.finditer(lowered):
            signature.append(match.group())
            positions.extend(range(match.start(), match.end()))
        return "".join(signature), positions
    signature, positions = [], []   # 个别字符小写后会变长（如 İ），逐字对位
    for index, character in enumerate(text):
        for lowered_character in character.lower():
            if _SIG_RUN.fullmatch(lowered_character):
                signature.append(lowered_character)
                positions.append(index)
    return "".join(signature), positions


def _candidate(text: str) -> tuple[str, int]:
    """一段定位文字 → (开头的签名, 开头之后还剩多少签名字符)。"""
    signature = _SIG_RE.sub("", (text or "").lower())
    return signature[:_HEAD], max(len(signature) - _HEAD, 0)


def _table_heads(block: dict) -> list[tuple[str, int]]:
    """表格块的定位候选，依次尝试：整张表开头的文字、第二行、第三行、表题。

    第一行常对不上（合并单元格、单元格文字被清洗改写），所以后面的行也拿来试。
    """
    body = block.get("table_body") or block.get("html") or ""
    rows: list[str] = []
    if "<tr" in body.lower():
        for row in _ROW.findall(body):
            cells = [html_mod.unescape(_TAG.sub("", cell)) for cell in _CELL.findall(row)]
            if cells:
                rows.append("".join(cells))
    elif "|" in body:
        rows = ["".join(part.strip() for part in line.split("|")) for line in body.splitlines()
                if "|" in line and not _RULE_ROW.fullmatch(line)]
    candidates: list[tuple[str, int]] = []
    if rows:
        head, rest = _candidate("".join(rows))
        candidates.append((head, rest))
        # 后面的行单独再试；剩余字数仍按整张表算，下一块才找得到
        for row in rows[1:3]:
            row_head = _candidate(row)[0]
            if row_head != head:
                candidates.append((row_head, max(len(head) + rest - len(row_head), 0)))
    caption = "".join(block.get("table_caption") or [])
    if caption.strip():
        candidates.append(_candidate(caption))
    return candidates


def _block_heads(block: dict) -> list[tuple[str, str, int]]:
    """一个版面块的定位候选：[(开头的签名, 类别, 剩余字数)]，依次尝试。"""
    kind = block.get("type") or ""
    if (kind in _SKIP_TYPES and not block.get("in_markdown")) or kind in ("image", "chart"):
        return []
    if kind == "table":
        return [(head, "table", rest) for head, rest in _table_heads(block)]
    if kind == "list" and isinstance(block.get("list_items"), list) and not (block.get("text") or "").strip():
        items: list = [item.get("text") if isinstance(item, dict) else item for item in block["list_items"]]
    else:
        items = [block.get("text")]
    texts = [text for text in items if isinstance(text, str) and text.strip()]
    return [(_candidate(text)[0], "text", _candidate(text)[1]) for text in texts]


def _text_anchors(content_list: list, runs: list[tuple[int, str, int, int]], source: str) -> list[dict]:
    signature, positions, blocks, tables = [], [], [], []
    for offset, text, block, table in runs:
        run_signature, run_positions = _run_signature(text)
        signature.append(run_signature)
        if source.startswith(text, offset):
            positions.extend(offset + position for position in run_positions)
        else:
            positions.extend([offset] * len(run_positions))  # 解码后的字符同属一个 HTML 实体
        blocks.extend([block] * len(run_positions))
        tables.extend([table] * len(run_positions))
    stream = "".join(signature)
    anchors: list[dict] = []
    used_text_blocks = set()
    cursor = 0   # 上一个命中的块在签名流里读到哪儿
    tail = 0     # 那个块开头之后还剩多少字：下一块理应从这里开始
    for index, block in enumerate(content_list):
        if not isinstance(block, dict):
            continue
        page = block.get("page_idx")
        bbox = valid_bbox(block.get("bbox"))
        if type(page) is not int or page < 0:
            continue
        equation = block.get("type") == "equation"
        for head, kind, rest in _block_heads(block):
            if not head:
                continue
            if len(head) < _MIN_SIG or equation:
                # 太短（「目录」「范围」），或公式（符号剥掉后没剩几个字）：满篇找太容易撞上别的文字，
                # 只在上一块结尾附近找
                found = stream.find(head, cursor + max(tail - _SHORT_REACH, 0), cursor + tail + _SHORT_REACH)
            else:
                found = stream.find(head, cursor)
            if found < 0:
                continue
            cursor, tail = found + len(head), rest
            offset = blocks[found]
            if kind == "text":
                if offset in used_text_blocks:
                    offset = positions[found]
                used_text_blocks.add(blocks[found])
            if kind == "table" and tables[found] >= 0:
                # 整张表共用一个锚点，放在第一个单元格的开头：点哪一行都算点到这张表
                cell = _CELL_TAG.search(source, tables[found])
                if cell:
                    offset = cell.end()
            anchors.append({"offset": offset, "page": page, "bbox": bbox, "kind": kind,
                            "block_index": index if block.get("type") in ("text", "table", "equation") else None})
            break
    return anchors


def page_anchors(doc_id, source: str, content_list) -> list[dict]:
    """正文 HTML 里每个版面块的页码锚点，按出现在正文里的顺序。

    返回 [{"offset", "page", "bbox", "kind"}]；offset 是插入锚点的位置。
    同一段落内的多个文字块分别定位到其文字开头。
    """
    parser = _VisibleText(source)
    parser.feed(source)
    parser.close()
    anchors = _text_anchors(content_list, parser.runs, source)
    by_name = {}
    for block in content_list:
        if isinstance(block, dict) and block.get("type") in ("image", "chart") and type(block.get("page_idx")) is int:
            name = (block.get("img_path") or "").rsplit("/", 1)[-1]
            if name:
                by_name[name] = {"page": block["page_idx"], "bbox": valid_bbox(block.get("bbox"))}
    for offset, src in parser.images:
        info = by_name.get(src.rsplit("/", 1)[-1])
        if info:
            anchors.append({"offset": offset, "page": info["page"], "bbox": info["bbox"], "kind": "image"})
    unique: list[dict] = []
    for anchor in sorted(anchors, key=lambda anchor: anchor["offset"]):
        if not unique or unique[-1]["offset"] != anchor["offset"]:
            unique.append(anchor)
    return unique


def _cache_path(doc_id):
    return _meta_dir(doc_id) / "page_anchors.json"


def annotate(doc_id, source: str, content_list, revision: str = "", *, pdf_path=None) -> str:
    """把页码锚点插进正文 HTML。没有 content_list 或任何一步出错都原样返回。

    结果按（正文内容, revision）缓存；revision 是 content_list 的版本标记，重新识别后变了就重算。
    """
    if not source or not isinstance(content_list, list) or not content_list:
        return source
    digest = hashlib.sha1(source.encode("utf-8")).hexdigest()
    cached: list = []
    path = _cache_path(doc_id)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(saved, dict) and saved.get("format") == _ANCHOR_FORMAT
                and saved.get("html") == digest and saved.get("revision") == revision
                and isinstance(saved.get("anchors"), list)):
            cached = saved["anchors"]
    except (OSError, ValueError):
        pass
    if cached:
        anchors = [{"offset": row[0], "page": row[1], "bbox": row[2], "kind": row[3], "block_index": row[4]}
                   for row in cached if isinstance(row, list) and len(row) == 5]
    else:
        try:
            if pdf_path:
                from .ocr_geometry import fill_pdf_boxes, pages_missing_boxes
                from .pdf_pages import PdfError, PdfPages
                missing = pages_missing_boxes(content_list)
                if missing:
                    try:
                        with PdfPages(pdf_path) as pdf:
                            for page, blocks in missing.items():
                                fill_pdf_boxes(pdf, page, blocks)
                    except (PdfError, OSError):
                        pass
            anchors = page_anchors(doc_id, source, content_list)
        except Exception:
            logger.warning("正文页码锚点计算失败（不影响查看）doc=%s", doc_id, exc_info=True)
            return source
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"format": _ANCHOR_FORMAT, "html": digest, "revision": revision, "anchors": [
                [a["offset"], a["page"], a["bbox"], a["kind"], a.get("block_index")] for a in anchors]}),
                encoding="utf-8")
        except OSError:
            logger.warning("正文页码锚点缓存写入失败 doc=%s", doc_id)
    parts: list[str] = []
    page_boxes = {}
    last = 0
    for anchor in anchors:
        offset = anchor["offset"]
        if not 0 <= offset <= len(source):
            continue
        box = anchor["bbox"]
        block_index = anchor.get("block_index")
        lazy = ""
        if not box and pdf_path and revision and block_index is not None:
            from .ocr_geometry import cached_boxes
            page = anchor["page"]
            if page not in page_boxes:
                page_boxes[page] = cached_boxes(doc_id, page, revision)
            known = page_boxes[page]
            if known is None:
                lazy = f' data-layout-block="{block_index}"'
            else:
                box = known.get(str(block_index))
        parts.append(source[last:offset])
        source_attr = f' data-source-block="{block_index}"' if pdf_path and block_index is not None else ""
        parts.append('<span%s class="doc-pg" data-page="%d"%s data-kind="%s"></span>' % (
            source_attr, anchor["page"], ' data-bbox="%s"' % ",".join(str(round(value, 2)) for value in box)
            if box else lazy, anchor["kind"]))
        last = offset
    parts.append(source[last:])
    return "".join(parts)


def annotate_document(doc, source: str, revision=None) -> str:
    """文档查看页用：按该文档落盘的 content_list 给正文 HTML 打页码锚点。"""
    from .provenance import load_content_list
    try:
        pdf_path = doc.file.path if doc.file else None
        if revision is None:
            from .ocr_geometry import layout_revision
            revision = layout_revision(doc.id, pdf_path) if pdf_path else ""
        return annotate(str(doc.id), source, load_content_list(doc.id), revision, pdf_path=pdf_path)
    except Exception:
        logger.warning("正文页码锚点读取失败（不影响查看）doc=%s", doc.id, exc_info=True)
        return source
