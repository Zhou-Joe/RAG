"""PDF 页访问：整页渲染、页文本、字符级定位框（PDFium，经 pypdfium2）。

替代 PyMuPDF（AGPL-3.0，公司开源许可登记不予批准）。pypdfium2 是 Google PDFium
（Chrome 的 PDF 引擎）的 Python 绑定，BSD-3-Clause / Apache-2.0。

坐标约定：交给调用方的框一律是「可见页」坐标——原点左上、已应用 /Rotate 与
CropBox，与 render_* 输出的位图对齐。PDFium 的字符框在未旋转的 PDF 用户空间
（原点左下、相对 MediaBox），由本模块换算。
"""
from __future__ import annotations

import functools
import io
import math
from pathlib import Path
import re
import threading
import unicodedata

import pypdfium2 as pdfium

_JPEG_QUALITY = 85
_CONTEXT_BEFORE, _CONTEXT_AFTER = 80, 100   # 命中处上下文：所在行里前 80、后 100 个字符
_WINDOW_MARGIN = 110                         # 窗口在上下文之外再各留一段，容下夹在中间的相邻行
# PDFium 页文本的换行记号：行尾 \r\n、段间 \r\r
_NEWLINE = re.compile(r"\r\n?|\n")
# 认不出 Unicode 的字形（如不换行连字符）PDFium 记成 U+FFFE：不是合法字符，进模型请求前去掉
_NONCHARACTER = re.compile(r"[\ufffe\uffff]")


class PdfError(RuntimeError):
    """PDF 打不开或内容损坏。"""


class PdfPasswordError(PdfError):
    """需要密码才能打开。"""


# PDFium 不是线程安全的（pypdfium2 的文档写明 inherently not thread-safe，它自己也不加锁），而线上
# 每个请求各跑一个线程：文档查看页滚动时一页一个请求，会同时进 PDFium。12 个线程同时开同一份 PDF，
# 七百多次调用坏了近七百次（Data format error，还有读非法内存）。所以进 PDFium 的调用一律排这把锁。
# 按调用持有、不按文档持有：一次调用都很短，别的线程能穿插进来。
_PDFIUM_LOCK = threading.RLock()


def _locked(function):
    """进 PDFium 的调用串行化。"""
    @functools.wraps(function)
    def run(*args, **kwargs):
        with _PDFIUM_LOCK:
            return function(*args, **kwargs)
    return run


def _pdfium_errors(function):
    def run(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except pdfium.PdfiumError as exc:
            raise PdfError(str(exc)) from exc
    return run


class PdfPages:
    """一本打开的 PDF。用 with 语句：用完即关，不占着源文件句柄。"""

    def __init__(self, source: str | Path | bytes):
        if not isinstance(source, bytes):
            source = Path(source)
        self._pdf = None
        try:
            with _PDFIUM_LOCK:
                self._pdf = pdfium.PdfDocument(source)
                self._pdf.init_forms()
        except pdfium.PdfiumError as exc:
            locked = exc.err_code in (pdfium.raw.FPDF_ERR_PASSWORD, pdfium.raw.FPDF_ERR_SECURITY)
            raise (PdfPasswordError if locked else PdfError)(str(exc)) from exc

    def __enter__(self) -> PdfPages:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        document, self._pdf = self._pdf, None
        if document is not None:
            with _PDFIUM_LOCK:
                document.close()

    def __del__(self) -> None:
        # 没走 with 就被丢掉时，别让库在别的线程里、不拿锁地关文档
        try:
            self.close()
        except Exception:
            pass  # 解释器退出时模块可能已经拆了

    def __len__(self) -> int:
        with _PDFIUM_LOCK:
            return len(self._pdf)

    @_pdfium_errors
    @_locked
    def bookmarks(self) -> list[tuple[int, int, str]]:
        """Return physical (one-based) pages and levels while the PDFium lock is held."""
        entries = []
        for mark in self._pdf.get_toc():
            dest = mark.get_dest()
            index = dest.get_index() if dest else None
            if index is not None and 0 <= index < len(self._pdf):
                entries.append((index + 1, mark.level + 1, mark.get_title()))
        return entries

    def _page(self, number: int):
        with _PDFIUM_LOCK:
            if not 0 <= number < len(self._pdf):
                raise IndexError(f"PDF 第 {number + 1} 页不存在（共 {len(self._pdf)} 页）")
            return self._pdf[number]

    @_pdfium_errors
    @_locked
    def render(self, number: int, *, image_format: str, max_side: float,
               scale_cap: float = math.inf, draw_forms: bool = True, region=None) -> bytes:
        """Render a page or a visible-page region in top-left 0–1000 coordinates."""
        page = self._page(number)
        try:
            width, height = page.get_size()
            crop = (0, 0, 0, 0)
            side = max(width, height, 1)
            if region is not None:
                x0, y0, x1, y1 = region
                if not (0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000):
                    raise ValueError('Invalid page region')
                # PDFium crops left, bottom, right, top after rotation. Allocate only
                # the requested bitmap, with a bounded scale even for tiny details.
                crop = (width*x0/1000, height*(1000-y1)/1000, width*(1000-x1)/1000, height*y0/1000)
                scale_cap = min(scale_cap, 12000/side)
                side = max(width*(x1-x0)/1000, height*(y1-y0)/1000, 1)
            scale = min(scale_cap, max_side / side)
            bitmap = page.render(scale=scale, may_draw_forms=draw_forms, crop=crop)
            try:
                # 位图与 PIL 图共享内存：位图必须活到编码结束
                image = bitmap.to_pil()
                try:
                    out = io.BytesIO()
                    image.save(out, image_format,
                               **({"quality": _JPEG_QUALITY} if image_format == "JPEG" else {}))
                finally:
                    image.close()
            finally:
                bitmap.close()
        finally:
            page.close()
        return out.getvalue()

    @_pdfium_errors
    @_locked
    def saved_inputs(self, number: int) -> list[dict]:
        from .pdf_annotations import page_entries
        page = self._page(number)
        try:
            return page_entries(page, number)
        finally:
            page.close()

    @_pdfium_errors
    @_locked
    def page_text(self, number: int) -> str:
        """页文本（保留换行）。扫描页没有文字层，返回空串。"""
        page = self._page(number)
        try:
            textpage = page.get_textpage()
            try:
                return _NONCHARACTER.sub("", _NEWLINE.sub("\n", textpage.get_text_range()))
            finally:
                textpage.close()
        finally:
            page.close()

    @_pdfium_errors
    @_locked
    def text_boxes(self, number: int, labels: list[str]) -> list[list[float] | None]:
        """Locate unique literal text on the visible PDF page. Coordinates follow render()."""
        page = self._page(number)
        try:
            textpage = page.get_textpage()
            try:
                chars, indices = [], []
                for index in range(textpage.count_chars()):
                    char = chr(pdfium.raw.FPDFText_GetUnicode(textpage, index))
                    key = _box_text(char)
                    chars.extend(key)
                    indices.extend([index] * len(key))
                stream = "".join(chars)
                crop, rotation, size = page.get_cropbox(), page.get_rotation(), page.get_size()
                result = []
                for label in labels:
                    key = _box_text(label)
                    start = stream.find(key)
                    if len(key) < 2 or start < 0 or stream.find(key, start + 1) >= 0:
                        result.append(None)
                        continue
                    boxes = [textpage.get_charbox(i) for i in dict.fromkeys(indices[start:start + len(key)])]
                    left = min(b[0] for b in boxes) - 1
                    bottom = min(b[1] for b in boxes) - 1
                    right = max(b[2] for b in boxes) + 1
                    top = max(b[3] for b in boxes) + 1
                    result.append(_normalize((left, bottom, right, top), crop, rotation, size))
                return result
            finally:
                textpage.close()
        finally:
            page.close()

    @_pdfium_errors
    @_locked
    def text_runs(self, number: int) -> list[tuple[str, list[float]]]:
        """文字层里连续排在一起的一段文字及其框（坐标同 render()），按内容流顺序；扫描页返回空表。

        同一基线上、间隔不超过一个字高的文字算一段（"NEXT ASSEMBLY" 是一段）；表格里两格之间
        的大间隔分成两段。供表单字段找旁边印着的标签用。
        """
        page = self._page(number)
        try:
            textpage = page.get_textpage()
            try:
                crop, rotation, size = page.get_cropbox(), page.get_rotation(), page.get_size()
                runs, chars, boxes = [], [], []

                def flush():
                    text = "".join(chars).strip()
                    if text and boxes:
                        box = _normalize((min(b[0] for b in boxes), min(b[1] for b in boxes),
                                          max(b[2] for b in boxes), max(b[3] for b in boxes)),
                                         crop, rotation, size)
                        if box:
                            runs.append((text, box))
                    chars.clear()
                    boxes.clear()

                previous = None
                for index in range(textpage.count_chars()):
                    char = chr(pdfium.raw.FPDFText_GetUnicode(textpage, index))
                    box = textpage.get_charbox(index)
                    if char.isspace():
                        # PDFium 补的换行分段；空格留在段内，间隔只量字与字之间的距离
                        if char != " ":
                            flush()
                            previous = None
                        elif chars:
                            chars.append(char)
                        continue
                    height = box[3] - box[1]
                    if height <= 0:
                        continue  # 没有框的字符不参与
                    if previous and (box[0] - previous[2] > max(height, previous[3] - previous[1])
                                     or abs(box[1] - previous[1]) > 0.5 * height):
                        flush()
                    chars.append(char)
                    boxes.append(box)
                    previous = box
                flush()
                return runs
            finally:
                textpage.close()
        finally:
            page.close()

    @_pdfium_errors
    @_locked
    def page_has_images(self, number: int) -> bool:
        """页面内容里直接画出的位图（不深入 Form XObject）。"""
        page = self._page(number)
        try:
            images = page.get_objects(filter=(pdfium.raw.FPDF_PAGEOBJ_IMAGE,), max_depth=1)
            return next(images, None) is not None
        finally:
            page.close()

    @_pdfium_errors
    @_locked
    def find_text(self, number: int, pattern: re.Pattern, needle: str) -> list[tuple[str, list[float]]]:
        """页内按「视觉行」匹配 pattern → [(行内上下文, 框)]。

        框是匹配字符的包围盒（四周各留 1pt）换算成可见页 0–1000 归一化坐标。
        needle 是 pattern 的字面量（忽略大小写）：先在去掉空白的页文本里找它，
        只对命中处前后各一段做逐字几何分析——图纸每页标题栏都带图号时，
        逐字分析整页会慢到不可用。
        """
        page = self._page(number)
        try:
            textpage = page.get_textpage()
            try:
                keep, compact = _compact_text(textpage)
                crop, rotation, size = page.get_cropbox(), page.get_rotation(), page.get_size()
                spans = [(max(0, keep[found.start()] - _CONTEXT_BEFORE - _WINDOW_MARGIN),
                          keep[found.end() - 1] + 1 + _CONTEXT_AFTER + _WINDOW_MARGIN)
                         for found in re.finditer(re.escape(needle), compact, re.IGNORECASE)]
                matches = []
                for start, stop in _merged(spans):
                    for line in _lines(_characters(textpage, start, stop)):
                        matches.extend(_line_hits(line, pattern, crop, rotation, size))
                return matches
            finally:
                textpage.close()
        finally:
            page.close()


class _Char:
    __slots__ = ("text", "box", "loose", "angle", "along", "across", "span", "space_before")

    def __init__(self, text, box, loose, angle):
        self.text, self.box, self.loose, self.angle = text, box, loose, angle
        self.along = self.across = self.span = 0.0
        self.space_before = False


_SPACE = _Char(" ", (0, 0, 0, 0), (0, 0, 0, 0), 0.0)


def _box_text(text: str) -> str:
    # Keep decimal points, signs and measurement units significant. PDFium can
    # insert spaces and newlines between glyphs that OCR reads as one line.
    return "".join(unicodedata.normalize("NFKC", ch).casefold() for ch in text if not ch.isspace())


def _compact_text(textpage) -> tuple[list[int], str]:
    """去掉全部空白的页文本（页面里的空格、PDFium 补的空格和换行都不算），
    以及每个字符在 PDFium 字符表里的下标。"""
    text = textpage.get_text_range(errors="surrogatepass")
    keep = [index for index, char in enumerate(text) if not char.isspace()]
    return keep, "".join(text[index] for index in keep)


def _merged(spans) -> list[list[int]]:
    """把相互重叠的窗口并成一个（spans 已按起点排序），同一行只分析一次。"""
    merged: list[list[int]] = []
    for start, stop in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], stop)
        else:
            merged.append([start, stop])
    return merged


def _characters(textpage, start: int, stop: int) -> list[_Char]:
    """PDFium 字符表 [start, stop) 里的页面字符：紧凑框 box（画高亮用）、松框 loose（分行用，同行字同高）。

    PDFium 自己补的换行、空格没有文字对象也没有位置，但它们是词边界——页面里的词间
    空隙靠定位留出来，没有空格字形。记到下一个真实字符的 space_before 上，成行后还原成空格。
    """
    chars, space = [], False
    for index in range(start, min(stop, textpage.count_chars())):
        obj = textpage.get_textobj(index)
        if obj is None:
            space = space or textpage.get_text_range(index, 1).isspace()
            continue
        matrix = obj.get_matrix()
        angle = math.degrees(math.atan2(matrix.b, matrix.a)) % 360
        # 正交方向只差浮点噪声时归到正交，免得同一行被拆成两行
        axis = round(angle / 90) * 90 % 360
        if min(abs(angle - axis), 360 - abs(angle - axis)) < 1:
            angle = float(axis)
        text = textpage.get_text_range(index, 1)
        if len(text) != 1:
            continue
        chars.append(_Char(text, textpage.get_charbox(index), textpage.get_charbox(index, loose=True), angle))
        chars[-1].space_before, space = space, False
    return chars


def _in_reading_order(line: list[_Char]) -> list[_Char]:
    """一行按书写方向排好，并把 PDFium 补的空白还原成行内空格（行首的不要）。"""
    line.sort(key=lambda item: item.along)
    spaced = []
    for char in line:
        if char.space_before and spaced:
            spaced.append(_SPACE)
        spaced.append(char)
    return spaced


def _lines(chars: list[_Char]):
    """字符 → 视觉行（自上而下；行内按书写方向自左向右排好序）。

    同一行 = 书写方向一致，且垂直于行方向的偏移相近：容差取字高的一半，
    同一基线上的大小字号、上下标都算同一行，相邻行不会并进来。
    """
    buckets = {}
    for char in chars:
        buckets.setdefault(round(char.angle / 2), []).append(char)
    for bucket in buckets.values():
        angle = math.radians(bucket[0].angle)
        sin, cos = math.sin(angle), math.cos(angle)
        for char in bucket:
            left, bottom, right, top = char.loose
            x, y = (left + right) / 2, (bottom + top) / 2
            char.along, char.across = x * cos + y * sin, -x * sin + y * cos
            char.span = abs((right - left) * sin) + abs((top - bottom) * cos)
        # 自上而下行序：across 是垂直于行、指向字头方向的偏移
        bucket.sort(key=lambda char: (-char.across, char.along))
        line, across, span = [], 0.0, 0.0
        for char in bucket:
            if line and abs(char.across - across / len(line)) > 0.5 * max(char.span, span / len(line)):
                yield _in_reading_order(line)
                line, across, span = [], 0.0, 0.0
            line.append(char)
            across, span = across + char.across, span + char.span
        if line:
            yield _in_reading_order(line)


def _line_hits(line: list[_Char], pattern: re.Pattern, crop, rotation, size) -> list[tuple[str, list[float]]]:
    text = "".join(char.text for char in line)
    hits = []
    for hit in pattern.finditer(text):
        box = _normalize(_union(line[hit.start():hit.end()]), crop, rotation, size)
        if box:
            hits.append((text[max(0, hit.start() - _CONTEXT_BEFORE):hit.end() + _CONTEXT_AFTER], box))
    return hits


def _union(chars: list[_Char]) -> tuple[float, float, float, float]:
    """匹配字符的包围盒，四周各留 1pt。"""
    boxes = [char.box for char in chars if char is not _SPACE]   # 还原出来的空格没有位置
    return (min(box[0] for box in boxes) - 1, min(box[1] for box in boxes) - 1,
            max(box[2] for box in boxes) + 1, max(box[3] for box in boxes) + 1)


def _normalize(box, crop, rotation, size) -> list[float] | None:
    """PDF 用户空间框 (l, b, r, t) → 可见页 0–1000 归一化框（原点左上）；落在裁切框外的丢弃。"""
    left, bottom, right, top = box
    crop_left, crop_bottom, crop_right, crop_top = crop
    left, bottom = max(left, crop_left), max(bottom, crop_bottom)
    right, top = min(right, crop_right), min(top, crop_top)
    if left >= right or bottom >= top or min(size) <= 0:
        return None
    width, height = crop_right - crop_left, crop_top - crop_bottom
    left, bottom, right, top = left - crop_left, bottom - crop_bottom, right - crop_left, top - crop_bottom
    # 以裁切框左下为原点的用户坐标 (u', v')（y 向上）→ 可见页 (x, y)（y 向下）
    if rotation == 90:
        left, bottom, right, top = bottom, left, top, right            # (v', u')
    elif rotation == 180:
        left, right = width - right, width - left                      # (W - u', v')
    elif rotation == 270:
        left, bottom, right, top = height - top, width - right, height - bottom, width - left  # (H - v', W - u')
    else:
        bottom, top = height - top, height - bottom                    # (u', H - v')
    return [round(left / size[0] * 1000, 2), round(bottom / size[1] * 1000, 2),
            round(right / size[0] * 1000, 2), round(top / size[1] * 1000, 2)]


def render_page(source: str | Path | bytes, number: int, *, image_format: str, max_side: float,
                scale_cap: float = math.inf) -> bytes:
    """渲染一页后立即关闭文档（单页场景）。越页抛 IndexError。"""
    with PdfPages(source) as pdf:
        return pdf.render(number, image_format=image_format, max_side=max_side, scale_cap=scale_cap)


def render_page_png(source: str | Path | bytes, number: int, max_side: float = 2400) -> bytes:
    """证据面板 / 图号定位：长边 ≤ 2400px，最多放大 2 倍。"""
    return render_page(source, number, image_format="PNG", max_side=max_side, scale_cap=2.0)


def render_page_jpeg(source: str | Path | bytes, number: int, max_side: float,
                     scale_cap: float = math.inf) -> bytes:
    """视觉模式整页图：等比缩到 max_side 内。"""
    return render_page(source, number, image_format="JPEG", max_side=max_side, scale_cap=scale_cap)
