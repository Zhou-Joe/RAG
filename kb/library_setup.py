"""Resolve guided library choices into the settings the ingestion paths use."""
import re

from .models import KnowledgeBase


Purpose = KnowledgeBase.Purpose
PURPOSE_HINTS = {
    Purpose.DOCUMENTS: "从手册、规范和说明书中查找答案与出处。",
    Purpose.RECORDS: "从一份或多份原文件设计追踪表，按明细、分组或交叉表查询。",
    Purpose.SHEETS: "将工作表逐行导入追踪表，按字段筛选、计数和汇总。",
    Purpose.GALLERY: "按画面搜索照片和 PDF 图册，照片按整图、图册按整页索引。",
    Purpose.DRAWINGS: "逐张识别图框、明细表、修订和视图，追溯零件与装配关系。",
    Purpose.SHAREPOINT: "定时同步 Windows 共享文件夹，或通过 Power Automate 同步 SharePoint、企业 OneDrive 文件夹。",
}


def library_settings(post):
    purpose = post.get("purpose")
    if purpose in ("outlook", "local"):
        # These providers share the folder source lifecycle, indexing and exclusion rules.
        purpose = Purpose.SHAREPOINT
    if purpose is None:  # Forms and clients predating the chooser.
        purpose = Purpose.SHEETS if post.get("table_query") == "on" else Purpose.DOCUMENTS
    elif purpose not in Purpose.values:
        raise ValueError("请选择知识库用途。")
    fields = []
    if purpose == Purpose.RECORDS:
        labels = [s.strip() for s in re.split(r"[,，\r\n]+", post.get("record_fields", "")) if s.strip()]
        labels = list(dict.fromkeys(labels))
        if (not labels and post.get("record_fields", "").strip()) or any(len(s) > 40 or "<" in s or ">" in s for s in labels):
            raise ValueError("每个字段名最多 40 个字符，不含尖括号。")
        from .tracker_subtables import configure
        fields = configure([{"label": label} for label in labels], post.get("subtable_specs"))
    return {
        "purpose": purpose,
        "table_query": purpose == Purpose.SHEETS,
        "default_page_embed": purpose in (Purpose.GALLERY, Purpose.DRAWINGS),
    }, fields
