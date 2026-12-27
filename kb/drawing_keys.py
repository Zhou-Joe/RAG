"""Canonical drawing groups and bounded lookup keys, independent of models or the image reader."""
import re
import unicodedata


def identifier(value):
    return re.sub(r'[\W_]', '', str(value).upper())


def canonical(value):
    """Retain significant punctuation and leading zeros, especially in revisions."""
    value = re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or ''))).upper()
    if ('?' in value or not identifier(value) or
            value in {'NA', 'N/A', 'NONE', 'TBD', 'UNKNOWN', 'ILLEGIBLE', 'UNREADABLE',
                      'VARIOUS', 'TABULATED', 'SEETABLE', '未知', '不详', '无', '无法识别'}):
        return ''
    return value


LOOKUPS = ('drawing', 'vendor_no', 'article', 'wdc')
INDEX_FIELDS = tuple('key_' + k for k in LOOKUPS) + ('key_group', 'key_revision')


def index_values(data):
    """Keys only narrow the SQL search. Always validate full values in the caller's visible set."""
    title = data.get('title') if isinstance(data, dict) else None
    if not isinstance(title, dict):
        title = {}
    return {**{'key_' + k: identifier(title.get(k, ''))[:160] for k in LOOKUPS},
            'key_group': canonical(title.get('drawing', ''))[:160],
            'key_revision': canonical(title.get('revision', ''))[:160]}
