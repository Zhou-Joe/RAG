"""Choose a first retrieval tool from readable table definitions, without reading records."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .models import KbTracker, TrackerSheet
from .tracker_sheets import readable_sheets
from .tracker_subtables import available_details, inherited_fields


@dataclass
class TrackerSchema:
    columns: list[str]
    details: dict[str, list[str]]
    sheet: dict | None = None

    def labels(self):
        yield from self.columns
        for name, columns in self.details.items():
            yield name
            yield from columns


def tracker_schemas(libraries):
    """Use the current readable design in preference to the tracker's original columns."""
    designs = {}
    for sheet in readable_sheets(TrackerSheet.objects.filter(tracker__kb__in=libraries)):
        designs.setdefault(sheet.tracker_id, sheet.definition)
    schemas = {}
    trackers = (KbTracker.objects.filter(enabled=True, kb__in=libraries).select_related("kb__parent")
                .only("fields", "enabled", "kb__slug", "kb__is_folder", "kb__category", "kb__table_query",
                      "kb__active_fields", "kb__parent__category", "kb__parent__table_query", "kb__parent__active_fields"))
    for tracker in trackers.iterator(chunk_size=100):
        sheet = designs.get(tracker.pk)
        columns = [f["label"] for f in sheet["fields"]] if sheet else inherited_fields(tracker)
        details = {f["label"]: [c["label"] for c in f["fields"]] for f in available_details(tracker)}
        if columns or details:
            schemas[tracker.kb.slug] = TrackerSchema(columns, details, sheet)
    return schemas


def _normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _mentions(text, label):
    term = _normalize(label)
    if len(term) < 2 or term.isdecimal() or term not in text:
        return False
    # ASCII word boundaries still allow a Chinese question around an English column name.
    return not term.isascii() or bool(re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])", text))


_OTHER_TASK = re.compile(
    r"原文|原件|原图|截图|照片|图片|图纸|图框|图号|物料清单|手册|章节|第\s*\d+\s*页|哪一页|页码|附件|邮件|"
    r"文件|文档|向量检索|操作步骤|怎么|如何|为什么|解释|翻译|改写|记住|不要用|不用追踪表|不用台账|"
    r"创建|新建|定时|提醒|自动采集|"
    r"\b(?:pdf|manuals?|documents?|files?|photos?|pictures?|images?|drawings?|bom|pages?|sections?|attachments?|"
    r"emails?|original|verbatim|quote|excerpt|explain|translate|rewrite|remember|why|how to|without|"
    r"do not use|don['’]t use|vector search|remind|schedule|create a tracker)\b")
_SUBTABLE = re.compile(r"子表|明细表|\b(?:subtables?|detail tables?)\b")
_RECORD = re.compile(
    r"追踪表|跟踪表|台账|明细|记录|多少|几条|几次|几份|哪些|列出|清单|统计|汇总|合计|平均|"
    r"最大|最小|最高|最低|最近|最新|上次|排名|趋势|对比|分组|筛选|逾期|到期|未完成|状态|哪天|什么时候|"
    r"\b(?:trackers?|records?|rows?|how many|how much|count|list|which|total|sum|average|"
    r"minimum|maximum|highest|lowest|last|latest|most recent|trend|compare|group by|"
    r"filter|overdue|due|pending|status|breakdown|when)\b")
_GENERIC = {"name", "date", "time", "status", "title", "id", "count", "number", "type", "description",
            "名称", "日期", "时间", "状态", "标题", "编号", "类型", "数量", "备注", "更新时间", "原始内容"}


def prefers_records(question):
    text = _normalize(question)
    return not _OTHER_TASK.search(text) and bool(_RECORD.search(text) or _SUBTABLE.search(text))


def first_tracker(question, batch, schemas, selected_slug):
    """Only narrow the first call for an unambiguous data request. Otherwise let the model choose."""
    text = _normalize(question)
    if not text or not schemas:
        return ""
    explicit_detail = _SUBTABLE.search(text)
    if _OTHER_TASK.search(text):
        if not explicit_detail:
            return ""
        # A table named e.g. 归档文档 or BOM is not itself a request for the source file.
        # Keep requests for the original, images, explanations, etc. outside the name intact.
        remaining = text
        for slug, schema in schemas.items():
            if not selected_slug or slug == selected_slug:
                for name in schema.details:
                    if _mentions(text, name):
                        remaining = remaining.replace(_normalize(name), " ")
        if _OTHER_TASK.search(remaining):
            return ""
    targeted = [selected_slug] if selected_slug else [
        kb.slug for kb in batch if _mentions(text, kb.name) or _mentions(text, kb.slug)
        or (kb.slug in schemas and schemas[kb.slug].sheet and _mentions(text, schemas[kb.slug].sheet["name"]))]
    intent = explicit_detail or _RECORD.search(text)
    if targeted:
        if len(targeted) != 1 or targeted[0] not in schemas:
            return ""
        slug = targeted[0]
        if intent or any(_mentions(text, field) for field in schemas[slug].labels()):
            return slug
        return ""

    # A common column like "Status" is insufficient for choosing a library in general chat.
    matches = []
    for slug, schema in schemas.items():
        hits = {_normalize(f) for f in schema.labels() if _mentions(text, f)}
        if hits - _GENERIC and (intent or len(hits) >= 2):
            matches.append(slug)
    return matches[0] if len(matches) == 1 else ""
