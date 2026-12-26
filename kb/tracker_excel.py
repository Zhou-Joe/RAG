"""Export visible tracker records and their independent one-to-many detail tables."""
from datetime import date, datetime, time
from io import BytesIO
import re
import unicodedata

from django.db.models import Exists, OuterRef
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ERROR_CODES, ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.worksheet.filters import AutoFilter
from openpyxl.worksheet.hyperlink import Hyperlink
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

from .feed_timestamps import display_time
from .models import TrackerRow
from .tracker_subtables import column_names, detail_parents, display_detail, specs


class ExportError(ValueError):
    """A complete export cannot fit in the requested format."""


def _text(value):
    text = ILLEGAL_CHARACTERS_RE.sub("", str(value)) if value is not None else ""
    if text.startswith(("=", "+", "-", "@")):
        text = "'" + text
    if len(text) > 32767:
        raise ExportError("单元格超过 Excel 的 32767 字符上限，无法完整导出。原值已保留。")
    return text


def _value(value, kind=None):
    # Keep identifiers exact. Excel's numeric representation has only 15 significant digits.
    if isinstance(value, int) and len(str(abs(value))) > 15:
        return _text(value)
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if kind == "number" and re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", value):
            if len(value.lstrip("-").replace(".", "")) <= 15:
                return float(value) if "." in value else int(value)
        try:
            if kind == "date" and len(value) == 10:
                return date.fromisoformat(value)
            if kind == "time" and len(value) in (5, 8):
                parsed = time.fromisoformat(value)
                if parsed.tzinfo is None:
                    return parsed
        except ValueError:
            pass
    return _text(value)


def _unique(name, used, limit):
    base = name[:limit].rstrip(" '") or "明细"
    candidate = base
    index = 1
    while candidate.casefold() in used:
        index += 1
        suffix = f" ({index})"
        candidate = base[:limit - len(suffix)] + suffix
    used.add(candidate.casefold())
    return candidate


def _width(value):
    # Account for wide CJK characters and room for the filter control.
    return min(48, 5 + sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1
                           for c in str(value)[:48]))


class _Sheet:
    """Sample a few rows for column widths before streaming potentially large sheets."""
    numeric = Alignment(horizontal="right", indent=1)
    centered = Alignment(horizontal="center")

    def __init__(self, sheet, headers, *, links=None, index=0):
        if len(headers) > 16384:
            raise ExportError(f"工作表「{sheet.title}」的列数超过 Excel 上限，请减少导出字段。")
        self.sheet = sheet
        self.index = index
        self.links = links or {}
        used = set()
        self.headers = [_unique(_text(name), used, 255) for name in headers]
        self.count = 0
        self.sample = []

    def append(self, values):
        if self.count >= 1048575:
            raise ExportError(f"工作表「{self.sheet.title}」的行数超过 Excel 上限，无法完整导出。")
        self.count += 1
        if self.sample is None:
            self._write(values)
        else:
            self.sample.append(values)
            if len(self.sample) == 32:
                self._start()

    def _write(self, values):
        # Leave space between adjacent numbers and identifiers, even with gridlines hidden.
        for i, value in enumerate(values):
            if isinstance(value, (int, float, date, time)):
                cell = WriteOnlyCell(self.sheet, value=value)
                if isinstance(value, datetime):
                    cell.number_format = "yyyy-mm-dd hh:mm"
                centered = isinstance(value, (bool, date, time)) or (self.index and i == 2) or i in self.links
                cell.alignment = self.centered if centered else self.numeric
                values[i] = cell
            elif value in ERROR_CODES:
                cell = WriteOnlyCell(self.sheet, value=value)
                cell.data_type = "s"
                values[i] = cell
        self.sheet.append(values)

    def _start(self):
        ws = self.sheet
        color = "116B68" if self.index else "203957"
        ws.sheet_properties.tabColor = color
        ws.freeze_panes = "C2" if self.links else "A2"
        ws.row_dimensions[1].height = 24
        header = []
        for i, label in enumerate(self.headers):
            col = get_column_letter(i + 1)
            ws.column_dimensions[col].width = max(13, _width(label), *(_width(row[i]) for row in self.sample))
            cell = WriteOnlyCell(ws, value=label)
            cell.data_type = "s"
            linked = i in self.links
            cell.font = Font(bold=True, color="124E83" if linked else "FFFFFF", size=11,
                             underline="single" if linked else None)
            cell.fill = PatternFill("solid", fgColor="D6ECFC" if linked else color)
            cell.alignment = Alignment(vertical="center", horizontal="center" if linked else "left")
            if i in self.links:
                title = self.links[i]
                cell.hyperlink = Hyperlink(ref=col + "1", location=quote_sheetname(title) + "!A1",
                                           tooltip=f"转到「{title}」")
            header.append(cell)
        ws.append(header)
        for values in self.sample:
            self._write(values)
        self.sample = None

    def finish(self):
        if self.sample is not None:
            self._start()
        if not self.count:
            return
        ref = f"A1:{get_column_letter(len(self.headers))}{self.count + 1}"
        if not self.links:
            self.sheet.auto_filter.ref = ref
            return
        # Write-only sheets cannot inspect cells to infer Excel table column names.
        table = Table(displayName=f"TrackerData_{self.index}", ref=ref, autoFilter=AutoFilter(ref=ref),
                      tableColumns=[TableColumn(id=i, name=h) for i, h in enumerate(self.headers, 1)])
        table.tableStyleInfo = TableStyleInfo(name="TableStyleMedium4" if self.index else "TableStyleMedium2",
                                              showRowStripes=True)
        self.sheet.tables.add(table)


def export(tracker, rows, labels):
    """Use one scoped query for all sheets. Never join sibling details to one another."""
    details = {f["label"]: f for f in specs(tracker.fields) if f["label"] in labels}
    plain = [label for label in labels if label not in details]
    types = {f["label"]: f.get("type") for f in tracker.fields if f.get("label") in plain}
    includes_source = tracker.kb.table_query or rows.filter(source_row__isnull=False).exists()
    source = ["工作表", "原始行号"] if includes_source else []
    if details:
        allowed = detail_parents(tracker, tracker.rows.filter(pk=OuterRef("pk")))
        rows = rows.annotate(can_export_details=Exists(allowed))
    book = Workbook(write_only=bool(details))
    first = book.active or book.create_sheet()
    first.title = "追踪表"
    titles = {first.title.casefold(), "history"}
    main_headers = (["记录ID", "记录名称"] if details else ["文档名"]) + source
    links, children = {}, {}
    for label in labels:
        if label not in details:
            main_headers.append(label)
            continue
        name = re.sub(r"[\\/*?:\[\]]", "_", ILLEGAL_CHARACTERS_RE.sub("", label)).strip(" '")
        sheet = book.create_sheet(_unique(name, titles, 31))
        links[len(main_headers)] = sheet.title
        main_headers.append(f"{label}（项数）")
        headers = (["记录ID", "记录名称", "明细序号"] + column_names(details[label]) + source
                   + [f"主表·{field}" for field in plain] + ["主表·状态", "主表·记录时间"])
        children[label] = _Sheet(sheet, headers, links={0: first.title}, index=len(children) + 1)
    main = _Sheet(first, main_headers + ["状态", "字段已变更", "记录时间", "错误"], links=links)
    statuses = dict(TrackerRow.Status.choices)
    try:
        records = rows.select_related("document", "item").defer(
            "document__md_content", "proposed_values", "field_sources", "proposed_sources", "report_source")
        for row in records.iterator(chunk_size=100):
            use_name = row.document_id or row.item_id or row.is_digest_result or "标题" in plain
            name = row.record_name if use_name else row.external_id or "数据记录"
            identity = ([f"R-{row.pk}"] if details else []) + [_text(name)]
            origin = [_text(row.source_sheet), row.source_row] if includes_source else []
            status = statuses.get(row.status, row.status)
            stamp = display_time(row, plain)
            if stamp is not None:
                stamp = _text(stamp)
            elif details:
                stamp = timezone.localtime(row.updated_at).replace(tzinfo=None, second=0, microsecond=0)
            else:
                stamp = row.updated_at.strftime("%Y-%m-%d %H:%M")
            native = details or row.source_row is not None
            values = {key: _value(row.values.get(key), types.get(key)) if native else _text(row.values.get(key))
                      for key in plain}
            context = origin + list(values.values()) + [status, stamp]
            for label, field in details.items():
                if not row.can_export_details:
                    values[label] = None
                    continue
                detail = display_detail(row.values.get(label), field, all_columns=True)
                values[label] = "格式异常" if detail.get("error") else detail["count"]
                for number, item in enumerate(detail["rows"], 1):
                    cells = [_value(v, column.get("type")) for v, column in zip(item, field["fields"])]
                    children[label].append(identity + [number] + cells + context)
            changed = "是" if row.schema_version < tracker.schema_version else ""
            main.append(identity + origin + [values[label] for label in labels]
                        + [status, changed, stamp, _text(row.error)])
        for output in (main, *children.values()):
            output.finish()
        buf = BytesIO()
        book.save(buf)
        return buf.getvalue()
    finally:
        # An over-limit cell can abort a streaming export after other tabs were started.
        if book.write_only:
            for sheet in book:
                if not sheet.closed and sheet._writer is not None:
                    sheet.close()
                    sheet._writer.cleanup()
        book.close()
