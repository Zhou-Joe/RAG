"""Read saved AcroForm values and review comments from an open PDFium page."""
from __future__ import annotations

import ctypes
from html.parser import HTMLParser

from pypdfium2 import raw

from .pdf_pages import _normalize


class _RichText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_endtag(self, tag):
        if tag in ("p", "div"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append("\n")


def _string(getter, *args):
    # PDFium reports the UTF-16LE size in bytes, including the terminating NUL.
    size = getter(*args, None, 0)
    if size <= 2 or size % 2:
        return ""
    buffer = (raw.FPDF_WCHAR * (size // 2))()
    written = getter(*args, buffer, size)
    if not 2 < written <= size:
        return ""
    return bytes(buffer)[:written - 2].decode("utf-16-le", errors="replace").replace("\x00", "").strip()


def _field(form, annotation):
    kind = raw.FPDFAnnot_GetFormFieldType(form, annotation)
    if kind in (raw.FPDF_FORMFIELD_UNKNOWN, raw.FPDF_FORMFIELD_PUSHBUTTON, raw.FPDF_FORMFIELD_SIGNATURE):
        return ""
    if raw.FPDFAnnot_GetFormFieldFlags(form, annotation) & raw.FPDF_FORMFLAG_TEXT_PASSWORD:
        return ""
    value = _string(raw.FPDFAnnot_GetFormFieldValue, form, annotation)
    if kind in (raw.FPDF_FORMFIELD_CHECKBOX, raw.FPDF_FORMFIELD_RADIOBUTTON):
        export = _string(raw.FPDFAnnot_GetFormFieldExportValue, form, annotation)
        checked = (value != "Off" and (value == export or not export)) if value else raw.FPDFAnnot_IsChecked(form, annotation)
        if checked:
            value = export or value or "已勾选"
        elif kind == raw.FPDF_FORMFIELD_RADIOBUTTON:
            return ""
        else:
            value = "未勾选"
    elif kind in (raw.FPDF_FORMFIELD_COMBOBOX, raw.FPDF_FORMFIELD_LISTBOX):
        selected = [_string(raw.FPDFAnnot_GetOptionLabel, form, annotation, index)
                    for index in range(raw.FPDFAnnot_GetOptionCount(form, annotation))
                    if raw.FPDFAnnot_IsOptionSelected(form, annotation, index)]
        value = "、".join(filter(None, selected)) or value
    if not value:
        return ""
    name = (_string(raw.FPDFAnnot_GetFormFieldAlternateName, form, annotation)
            or _string(raw.FPDFAnnot_GetFormFieldName, form, annotation) or "表单字段")
    return f"{name}：{value}"


def _comment(annotation):
    value = _string(raw.FPDFAnnot_GetStringValue, annotation, b"Contents")
    if not value:
        rich = _RichText()
        rich.feed(_string(raw.FPDFAnnot_GetStringValue, annotation, b"RC"))
        rich.close()
        value = "".join(rich.parts).strip()
    if not value:
        return ""
    author = _string(raw.FPDFAnnot_GetStringValue, annotation, b"T")
    return f"批注（{author}）：{value}" if author else f"批注：{value}"


def page_entries(page, number):
    """Called under the PDFium lock. Boxes share the renderer's crop and rotation."""
    entries = []
    for index in range(raw.FPDFPage_GetAnnotCount(page)):
        annotation = raw.FPDFPage_GetAnnot(page, index)
        if not annotation:
            continue
        try:
            if raw.FPDFAnnot_GetFlags(annotation) & (raw.FPDF_ANNOT_FLAG_HIDDEN | raw.FPDF_ANNOT_FLAG_INVISIBLE):
                continue
            kind = raw.FPDFAnnot_GetSubtype(annotation)
            if kind == raw.FPDF_ANNOT_WIDGET and page.formenv:
                text = _field(page.formenv, annotation)
            elif kind in (raw.FPDF_ANNOT_TEXT, raw.FPDF_ANNOT_FREETEXT, raw.FPDF_ANNOT_HIGHLIGHT,
                          raw.FPDF_ANNOT_UNDERLINE, raw.FPDF_ANNOT_STRIKEOUT, raw.FPDF_ANNOT_SQUIGGLY,
                          raw.FPDF_ANNOT_LINE, raw.FPDF_ANNOT_SQUARE, raw.FPDF_ANNOT_CIRCLE, raw.FPDF_ANNOT_POLYGON,
                          raw.FPDF_ANNOT_POLYLINE, raw.FPDF_ANNOT_INK, raw.FPDF_ANNOT_CARET, raw.FPDF_ANNOT_STAMP):
                text = _comment(annotation)
            else:
                continue
            if text:
                entry = {"type": "text", "text": text, "page_idx": number,
                         "pdf_input": "field" if kind == raw.FPDF_ANNOT_WIDGET else "comment"}
                rect = raw.FS_RECTF()
                if raw.FPDFAnnot_GetRect(annotation, ctypes.byref(rect)):
                    box = _normalize((rect.left, rect.bottom, rect.right, rect.top), page.get_cropbox(),
                                     page.get_rotation(), page.get_size())
                    if box:
                        entry["bbox"] = box
                entries.append(entry)
        finally:
            raw.FPDFPage_CloseAnnot(annotation)
    return entries
