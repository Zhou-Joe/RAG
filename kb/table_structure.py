"""Parse HTML table cells without assumptions about attribute order or quoting."""
import re
from html.parser import HTMLParser

MAX_SPAN = 1000  # the widest merge a cell is read to have
_TAG = re.compile(r"<table\b[^>]*>|</table\s*>", re.IGNORECASE)
NESTED, SPAN, LOOSE, OPEN = "嵌套表格", "合并单元格跨度异常", "单元格不在行内", "表格未闭合"


class TableParser(HTMLParser):
    """The cells of one table in document order. OCR now and then writes a table wrong: a span no table can
    have, a table inside a cell, a tag left open. Each is read by assuming the plainest structure that keeps
    every word, and recorded in `issues`, rather than failing the whole document."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = None
        self.cell = None
        self.depth = 0
        self.gap = ''  # the boundary last met inside the open cell, written only if something follows it
        self.issues = set()

    # HTML allows omitting </td>, </th> and </tr>; the next cell, row or </table>
    # closes them implicitly. OCR output relies on this for final rows.
    def _close_cell(self):
        if self.cell is not None:
            cell = self.cell
            cell['text'] = ' '.join(''.join(cell.pop('parts')).split())
            self.row.append(cell)
            self.cell = None

    def _close_row(self):
        self._close_cell()
        if self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def _start_cell(self, header=False):
        self.cell = {'parts': [], 'rowspan': 1, 'colspan': 1, 'header': header}
        self.gap = ''

    def _span(self, value):
        try:
            span = int(value)
        except (ValueError, TypeError):
            span = 0
        if not 1 <= span <= MAX_SPAN:
            self.issues.add(SPAN)
            return 1
        return span

    def _boundary(self, separator):
        """Inside a cell that holds a nested table: the end of its text, of one of its rows or of the table."""
        self.gap = self.gap or separator

    def _write(self, text):
        if self.cell is not None:
            if text.strip() and self.gap and any(part.strip() for part in self.cell['parts']):
                self.cell['parts'].append(self.gap)
            self.gap = ''
            self.cell['parts'].append(text)

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.depth += 1
            if self.depth > 1:
                self.issues.add(NESTED)
                self._boundary('；')
                if self.cell is None:
                    # The nested table sits where no cell holds it: one is opened so that its text is kept.
                    self.row = self.row or []
                    self._start_cell()
        elif tag == 'tr':
            if self.depth > 1:
                self._boundary('；')
            else:
                self._close_row()
                self.row = []
        elif tag in ('td', 'th'):
            if self.depth > 1:
                self._boundary(' | ')
                return
            if self.row is None:
                self.issues.add(LOOSE)
                self.row = []
            self._close_cell()
            self._start_cell(tag == 'th')
            attrs = dict(attrs)
            self.cell['rowspan'] = self._span(attrs.get('rowspan', '1'))
            self.cell['colspan'] = self._span(attrs.get('colspan', '1'))
        elif tag in ('br', 'p', 'div') and self.cell is not None:
            self._write(' ')

    def handle_data(self, text):
        self._write(text)

    def handle_endtag(self, tag):
        # What closes a row or a cell of a nested table ends nothing in the table around it.
        if self.depth > 1:
            if tag == 'table':
                self.depth -= 1
                self._boundary('；')
        elif tag in ('td', 'th'):
            self._close_cell()
        elif tag == 'tr':
            self._close_row()
        elif tag == 'table':
            self._close_row()
            self.depth = 0


def read_table(source):
    """The cells of one table in document order, and what had to be assumed to read it."""
    parser = TableParser()
    parser.feed(source)
    parser.close()
    if parser.cell is not None or parser.row is not None or parser.depth:
        parser.issues.add(OPEN)
    parser._close_row()
    return parser.rows, sorted(parser.issues)


def parse_table(source):
    return read_table(source)[0]


def table_spans(markup):
    """Where each complete table of a document begins and ends, a nested table counted inside the table around
    it. A start that nothing closes is not read as a table: read as one it would only hide the tables after it.
    What follows such a start stays as it is, since nothing says where that table would have ended."""
    tags = [(match.start(), match.end(), match.group()[1] == '/') for match in _TAG.finditer(markup or '')]
    ignored = set()
    # Two passes are enough: leaving out a start that nothing closes changes no other pairing.
    for _ in range(2):
        opens, spans = [], []
        for index, (start, end, closing) in enumerate(tags):
            if index in ignored:
                continue
            if closing:
                if opens:
                    opened = opens.pop()[0]
                    if not opens:
                        spans.append((opened, end))
            else:
                opens.append((start, index))
        if not opens:
            break
        # Nothing closes these: read as tables they would only hide the tables after them.
        ignored.update(index for _, index in opens)
    return spans


def damaged_tables(markup):
    """How many tables of a document could only be read by assuming what their markup wrote wrong or left open."""
    return sum(1 for start, end in table_spans(markup or '') if read_table(markup[start:end])[1])


def table_grid(source):
    """还原合并单元格，返回矩形网格及原始行元数据。"""
    rows = parse_table(source)
    grid = {}
    width = 0
    for ri, cells in enumerate(rows):
        column = 0
        for cell in cells:
            rs, cs = cell['rowspan'], cell['colspan']
            while any((ri, column + offset) in grid for offset in range(cs)):
                column += 1
            if column + cs > 4096 or ri + rs > len(rows) or len(grid) + rs * cs > 200000:
                raise ValueError('表格跨度或尺寸异常，请检查原表')
            for row in range(ri, ri + rs):
                for col in range(column, column + cs):
                    if (row, col) in grid:
                        raise ValueError('表格单元格跨度冲突')
                    grid[row, col] = cell['text']
            column += cs
            width = max(width, column)
    return [[grid.get((ri,col),'') for col in range(width)] for ri in range(len(rows))], rows


def table_text(source):
    grid, rows = table_grid(source)
    width = len(grid[0]) if grid else 0
    rendered = []
    for ri, cells in enumerate(rows):
        if len(cells) == 1 and cells[0]['colspan'] == width and cells[0]['rowspan'] == 1:
            rendered.append(cells[0]['text'])
        else:
            rendered.append(' | '.join(grid[ri]).rstrip(' |'))
    return '\n'.join(rendered)
