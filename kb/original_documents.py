"""Read actual table cells from one already-authorized document at a time."""
import hashlib
import html
import json
import re
from dataclasses import dataclass

from django.core.cache import cache

from .knowledge_tables import separator, split_cells
from .table_structure import table_grid

HTML_TABLE = re.compile(r"<table\b[^>]*>.*?</table\s*>", re.I | re.S)
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
SPREADSHEET = {"csv", "tsv", "xlsx", "xlsm"}


def labels(values):
    result, seen = [], set()
    for index, value in enumerate(values, 1):
        base = str(value or "").strip() or f"Column {index}"
        name, copy = base, 2
        while name in seen:
            name, copy = f"{base} ({copy})", copy + 1
        seen.add(name)
        result.append(name)
    return result


@dataclass
class Table:
    title: str
    fields: list
    rows: list | None
    worksheet: str | None = None
    error: str = ""

    def key(self, index):
        # An edited header must not inherit the timestamp choice for a different column.
        token = json.dumps([self.title, self.fields], ensure_ascii=False).encode()
        return f"{index}-{hashlib.sha256(token).hexdigest()[:16]}"


def markdown_tables(source, title):
    group = []
    fence = ""
    for line in source.splitlines() + [""]:
        clean = line.strip()
        if clean.startswith(("```", "~~~")):
            if not fence: fence = clean[:3]
            elif clean.startswith(fence): fence = ""
        if fence:
            continue
        if "|" in clean:
            group.append(clean)
            continue
        if len(group) >= 2:
            # CommonMark also accepts tables without leading and trailing pipes.
            lines = [(("" if x.startswith("|") else "|") + x + ("" if x.endswith("|") else "|")) for x in group]
            for k in range(1, len(lines)):
                if not separator(lines[k]):
                    continue
                fields = labels(split_cells(lines[k-1]))
                data = [[cell.replace("\\|", "|") for cell in split_cells(row)] for row in lines[k+1:]]
                width = max([len(fields), *(len(row) for row in data)])
                yield Table(title, labels([*fields, *([""] * (width-len(fields)))]), data)
                break
        group = []
        if match := HEADING.match(clean):
            title = match[1]


def text_tables(source, file_type):
    offset, title = 0, ""
    for match in HTML_TABLE.finditer(source):
        prefix = source[offset:match.start()]
        yield from markdown_tables(prefix, title)
        headings = [item[1] for line in prefix.splitlines() if (item := HEADING.match(line.strip()))]
        if headings:
            title = headings[-1]
        offset = match.end()
        markup = match[0]
        if file_type in SPREADSHEET and markup.startswith("<table><thead><tr><th>行号</th>"):
            # spreadsheet_to_markdown generated this rectangular table without spans.
            # Read it directly so a large workbook does not need the OCR merger's cell map.
            row_pattern = re.compile(r"<tr>(.*?)</tr>", re.S)
            cells = re.compile(r"<td>(.*?)</td>", re.S)
            rows = [[html.unescape(re.sub(r"<br\s*/?>", "\n", cell, flags=re.I)) for cell in cells.findall(row)]
                    for row in row_pattern.findall(markup) if "<td>" in row]
            if rows:
                yield Table(title, labels(["行号", *rows[0][1:]]), rows[1:])
            continue
        try:
            grid, meta = table_grid(markup)
        except ValueError as exc:
            yield Table(title, [], [], error=str(exc))
            continue
        if not grid:
            continue
        head = 1
        while head < len(meta) and meta[head] and all(cell["header"] for cell in meta[head]):
            head += 1
        field_names = [" / ".join(dict.fromkeys(row[col] for row in grid[:head] if row[col])) for col in range(len(grid[0]))]
        if file_type in SPREADSHEET and head == 1 and field_names[0] == "行号" and len(grid) > 1:
            field_names, head = ["行号", *grid[1][1:]], 2
        yield Table(title, labels(field_names), grid[head:])
    yield from markdown_tables(source[offset:], title)


def tables(document):
    source = document.md_content or ""
    if document.file_type in SPREADSHEET and source.lstrip().startswith("{"):
        try:
            manifest = json.loads(source)
        except ValueError:
            manifest = None
        if isinstance(manifest, dict) and manifest.get("kind") == "spreadsheet_rows":
            for sheet in manifest.get("sheets", []):
                if sheet["columns"]:
                    yield Table(sheet["sheet"], [c["field"] for c in sheet["columns"]], None, sheet["sheet"])
            return
    found = False
    for table in text_tables(source, document.file_type):
        found = True
        yield table
    if not found and document.html_content:
        yield from text_tables(document.html_content, document.file_type)


def _cache_key(doc):
    return f"original-tables:v1:{doc.pk}:{doc.updated_at.isoformat()}"


def _remember(doc, key, table):
    # Large sources live in their original storage. Cache small parsed tables for repeated sorts.
    if table.rows is not None and len(table.rows) * max(len(table.fields), 1) > 8000:
        return
    if sum(len(str(cell)) for row in table.rows or [] for cell in row) > 120000:
        return
    cache.set(_cache_key(doc) + ":" + key, table, timeout=180)


def table_menu(doc):
    cache_key = _cache_key(doc)
    menu = cache.get(cache_key)
    if menu is None:
        menu = []
        for i, table in enumerate(tables(doc)):
            key = table.key(i)
            menu.append({"key": key, "title": table.title, "number": i+1})
            if i < 3:
                _remember(doc, key, table)
        cache.set(cache_key, menu, timeout=180)
    return menu


def selected_table(doc, key):
    if not isinstance(key, str) or not re.fullmatch(r"[0-9]{1,8}-[a-f0-9]{16}", key):
        return None
    row = cache.get(_cache_key(doc) + ":" + key)
    if row is None:
        row = next((t for i, t in enumerate(tables(doc)) if t.key(i) == key), None)
        if row:
            _remember(doc, key, row)
    if row and row.error:
        raise ValueError(row.error)
    return row
