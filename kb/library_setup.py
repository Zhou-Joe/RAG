"""Resolve guided library choices into the settings the ingestion paths use."""
import re

from .models import KnowledgeBase


Purpose = KnowledgeBase.Purpose
PURPOSE_HINTS = {
    Purpose.DOCUMENTS: "从手册、规范和说明书中查找答案与出处。",
    Purpose.RECORDS: "每条记录可关联一份或多份文件，按你设置的字段登记。",
    Purpose.SHEETS: "搜索工作表里的知识，或按行筛选、统计数据。",
    Purpose.GALLERY: "浏览照片和 PDF 图册，按画面内容查找图片。",
}


def library_settings(post):
    purpose = post.get("purpose")
    if purpose is None:  # Forms and clients predating the chooser.
        purpose = Purpose.SHEETS if post.get("table_query") == "on" else Purpose.DOCUMENTS
        sheet_mode = "rows"
    else:
        if purpose not in Purpose.values:
            raise ValueError("请选择知识库用途。")
        sheet_mode = post.get("sheet_mode", "search")
    if purpose == Purpose.SHEETS and sheet_mode not in ("rows", "search"):
        raise ValueError("请选择工作表的查询方式。")
    layout = post.get("pdf_layout", "text")
    if purpose in (Purpose.DOCUMENTS, Purpose.RECORDS) and layout not in ("text", "visual"):
        raise ValueError("请选择 PDF 的内容类型。")
    fields = []
    if purpose == Purpose.RECORDS:
        labels = [s.strip() for s in re.split(r"[,，\r\n]+", post.get("record_fields", "")) if s.strip()]
        labels = list(dict.fromkeys(labels))
        if not labels or any(len(s) > 40 or "<" in s or ">" in s for s in labels):
            raise ValueError("请至少填写一个追踪字段，每个字段名最多 40 个字符，不含尖括号。")
        fields = [{"label": label} for label in labels]
    return {
        "purpose": purpose,
        "table_query": purpose == Purpose.SHEETS and sheet_mode == "rows",
        "default_page_embed": purpose == Purpose.GALLERY or (purpose in (Purpose.RECORDS, Purpose.DOCUMENTS) and layout == "visual"),
    }, fields
