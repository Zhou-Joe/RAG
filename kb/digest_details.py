"""Bounded, schema-projected detail rows for Digest and scheduled reports."""
import json

from .report_digest import MAX_PROMPT_BYTES, NumericStats
from .tracker_subtables import available_details, normalize_detail


def detail_schemas(tracker, fields, sheet=None):
    # A document design has its own data. Matching a raw column label does not make
    # the design's values a subtable. Record projections can expose the original cell.
    if sheet and sheet.definition['source'] == 'documents':
        return {}
    return {s['label']: s for s in available_details(tracker) if s['label'] in fields}


def detail_rows(value, schema):
    """Use only declared columns, including for historical JSON containing extra keys."""
    columns = [c['label'] for c in schema['fields']]
    for row in json.loads(normalize_detail(value, schema)):
        yield {k: row.get(k) for k in columns}


_ITEMS = ('指标名称', '项目名称', '检测项目', '检验项目', '指标', '项目', '品名', '零件名称',
          'metric', 'metric name', 'indicator', 'item', 'item name', 'parameter', 'analyte')
_UNITS = ('单位', '计量单位', '检测单位', 'unit', 'units')


def unit_columns(schema):
    return [f['label'] for f in schema['fields'] if f['label'].casefold() in _UNITS]


class DetailSummary:
    """Never combine different metrics or units, or include arbitrary text in totals-only output."""

    def __init__(self, schema):
        self.schema = schema
        self.columns = [f['label'] for f in schema['fields']]
        self.numbers = [f['label'] for f in schema['fields'] if f['type'] == 'number']
        names = {k.casefold(): k for k in self.columns}
        self.groups = [names[k] for k in (*_ITEMS, *_UNITS) if k in names]
        self.has_item = any(k in names for k in _ITEMS)
        self.count = self.size = 0
        self.stats = {}

    def add(self, value, totals_only):
        matrix = []
        for row in detail_rows(value, self.schema):
            self.count += 1
            if not totals_only:
                matrix.append([row[k] for k in self.columns])
            elif self.has_item and self.numbers:
                key = tuple(row[k] for k in self.groups)
                if key not in self.stats:
                    # A high-cardinality label must not create unbounded aggregate state.
                    self.size += len(json.dumps(key, ensure_ascii=False).encode()) + 64 * len(self.numbers)
                    if self.size > MAX_PROMPT_BYTES:
                        raise ValueError('明细统计分组过多，请缩短跨库分析范围。')
                    self.stats[key] = {k: NumericStats() for k in self.numbers}
                for k, column in self.stats[key].items():
                    column.add(row[k])
        return matrix

    def facts(self, visible):
        info = {'columns': self.columns, 'count': self.count}
        if self.schema.get('date_field') in visible:
            info['date_field'] = self.schema['date_field']
        if self.stats:
            info['groups'] = [
                {'keys': dict(zip(self.groups, key)),
                 'numeric_statistics': {k: column.facts() for k, column in values.items()}}
                for key, values in self.stats.items()
            ]
        return info
