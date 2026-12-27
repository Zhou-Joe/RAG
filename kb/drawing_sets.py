"""Logical drawing records computed only from the caller's visible, indexed sheets."""
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata

from django.db.models import Q

from .drawing_catalog import compare, title_ids
from .drawing_keys import LOOKUPS, canonical, identifier
from .drawing_reader import COLUMNS
from .pdf_pages import PdfError, PdfPages


def drawing_key(root, pk, title):
    number = canonical(title.get('drawing', ''))
    if not number or not canonical(title.get('revision', '')):
        return root, None, pk
    return root, number, None


def key_for(sheet):
    lib = sheet.document.kb
    return drawing_key(lib.parent_id or lib.pk, sheet.pk, sheet.data['title'])


def related_ids(sheets, *, number='', sheet_id=0, revision=''):
    """Expand an alias hit to the drawing, never use the alias as the grouping key."""
    key = identifier(number)
    version = canonical(revision)

    def candidates(condition):
        # Keep authorization and the caller's ordering on both passes. Index
        # keys are bounded prefixes and can collide, so recheck the full title.
        if revision:
            condition &= Q(key_revision=version[:160]) | Q(key_revision__isnull=True)
        # A separate index-only candidate query prevents SQLite from
        # scanning every BOM through the document FK before testing aliases.
        ids = sheets.model.objects.filter(condition).order_by().values('pk')
        for pk, root, lib, title in sheets.filter(pk__in=ids).values_list(
                'pk', 'document__kb__parent_id', 'document__kb_id', 'data__title'):
            if not isinstance(title, dict):
                continue
            if not revision or canonical(title.get('revision', '')) == version:
                yield pk, drawing_key(root or lib, pk, title), title

    if sheet_id:
        lookup = Q(pk=sheet_id)
    else:
        if not key:
            return []
        lookup = Q(key_drawing__isnull=True)
        for field in LOOKUPS:
            lookup |= Q(**{'key_' + field: key[:160]})
    hits = {group for _, group, title in candidates(lookup) if sheet_id or key in title_ids(title)}
    if not hits:
        return []
    numbers = {n[:160] for _, n, _ in hits if n}
    singles = {pk for _, _, pk in hits if pk}
    groups = Q(key_group__in=numbers) | Q(pk__in=singles) | Q(key_group__isnull=True)
    return [pk for pk, group, _ in candidates(groups) if group in hits]


def printed_page(label):
    """PDF page and slide indices are source coordinates, never drawing sheet numbers."""
    label = unicodedata.normalize('NFKC', label).strip()
    match = re.fullmatch(r'(?:SHEET|SHT\.?|PAGE|第)?\s*[:#]?\s*(\d{1,4})\s*[张頁页]?'
                         r'(?:\s*[,，]?\s*(?:OF|/|共)\s*(\d{1,4})\s*[张頁页]?)?', label, re.I)
    if not match:
        return None, None
    page, total = int(match[1]), int(match[2]) if match[2] else None
    return (page or None), total


@lru_cache(maxsize=128)
def _pdf_digest(path, size, modified, page):
    # Match the source viewer and include saved annotations that may not be rendered.
    with PdfPages(path) as pdf:
        digest = sha256(pdf.render(page, image_format='PNG', max_side=3600))
        annotations = pdf.saved_inputs(page)
        for entry in annotations:
            entry.pop('page_idx', None)
        digest.update(json.dumps(annotations, sort_keys=True).encode())
        return digest.digest()


def _fingerprint(sheet):
    if sheet.image:
        return sheet.image
    try:
        path = Path(sheet.document.file.path)
        stat = path.stat()
        return _pdf_digest(path, stat.st_size, stat.st_mtime_ns, sheet.page - 1)
    except (PdfError, OSError, IndexError, ValueError):
        return sheet.pk  # An unavailable source cannot establish a duplicate.


@dataclass
class Slot:
    number: int | None
    sources: list

    def __post_init__(self):
        self.primary = self.sources[0]
        self.variants = len(self.sources) > 1 and len({_fingerprint(s) for s in self.sources}) > 1
        self.different_readings = any(compare(self.primary, s) for s in self.sources[1:])


def _normalized(value):
    return ' '.join(value.split()).casefold()


def _merge(sources, group):
    """Keep every distinct reading and link to every occurrence, without adding quantities."""
    key = {'bom': 'item', 'notes': 'number', 'revisions': 'rev'}.get(group)
    buckets = defaultdict(dict)
    for sheet in sources:
        data = sheet.data[group]
        if key:
            rows = ((str(i), {k: row[k] for k in COLUMNS[group] if row.get(k)})
                    for i, row in enumerate(data))
        else:
            rows = ((k, {k: data[k]}) for k in COLUMNS[group] if data.get(k))
        for pos, fields in rows:
            if group == 'title':
                if pos in ('sheet', 'scale') or (pos in ('title', 'type') and sheet != sources[0]):
                    continue
                if pos in ('next_assembly', 'final_assembly') and sheet.data.get('assembly_status', {}).get(pos):
                    continue
            signature = tuple((k, _normalized(v)) for k, v in fields.items())
            if key:
                # Unnumbered components may genuinely repeat.
                label = _normalized(fields.get(key, '')) or (
                    (sheet.printed_number or sheet.pk, pos) if group == 'bom' else signature)
            else:
                label = pos
            row = buckets[label].setdefault(signature, {'fields': fields, 'sources': []})
            row['sources'].append({'sheet_id': sheet.pk, 'number': sheet.printed_number, 'path': f'{group}.{pos}'})
    result = []
    for label, alternatives in buckets.items():
        conflict = len(alternatives) > 1 and label not in ('next_assembly', 'final_assembly')
        result.extend(dict(row, conflict=conflict) for row in alternatives.values())
    return result, len(buckets)


def document_bom(sheets):
    """Reuse the drawing tool's item merge without rendering PDF variants during archive sync."""
    versions = defaultdict(list)
    for sheet in sheets:
        if not sheet.data.get('bom'):
            continue
        title = sheet.data.get('title') or {}
        # Missing drawing/revision identifiers deliberately give each sheet its own group.
        key = drawing_key(sheet.document_id, sheet.pk, title)
        sheet.printed_number, _ = printed_page(title.get('sheet', ''))
        versions[key, canonical(title.get('revision', ''))].append(sheet)
    for group in versions.values():
        pages = {s.pk: s.page for s in group}
        title = group[0].data.get('title') or {}
        for row in _merge(group, 'bom')[0]:
            yield title, row, sorted({pages[source['sheet_id']] for source in row['sources']})


class Revision:
    def __init__(self, sources):
        pages = defaultdict(list)
        totals = set()
        for s in sources:
            s.printed_number, total = printed_page(s.data['title'].get('sheet', ''))
            if total is not None:
                totals.add(total)
            pages[s.printed_number or -s.pk].append(s)
        self.slots = [Slot(n if n > 0 else None, sorted(pages[n], key=lambda s: (not s.reviewed_at, s.pk)))
                      for n in sorted(pages, key=lambda n: (n < 0, abs(n)))]
        self.sources = [s for slot in self.slots for s in slot.sources]
        self.primary = self.sources[0]
        self.revision = self.primary.data['title'].get('revision', '')
        self.unidentified = key_for(self.primary)[1] is None
        self.reviewed = all(s.reviewed_at for s in sources)
        self.variants = any(slot.variants for slot in self.slots)
        self.count = len(self.slots)
        self.inconsistent = len(totals) > 1 or bool(totals and max(pages) > min(totals)) or 0 in totals
        self.total = next(iter(totals)) if totals and not self.inconsistent else None
        unknown = any(n < 0 for n in pages)
        self.missing = [n for n in range(1, (self.total or 0)+1) if n not in pages] if not unknown else []
        self.complete = bool(self.total and not unknown and not self.missing)
        self.groups = {}
        for group in ('title', 'specs', 'bom', 'revisions', 'notes'):
            self.groups[group], count = _merge(self.sources, group)
            if group == 'bom':
                self.bom_count = count
        self.conflicts = (any(slot.different_readings for slot in self.slots) or
                          any(row['conflict'] for rows in self.groups.values() for row in rows))

    def slot_for(self, sheet):
        return next(slot for slot in self.slots if sheet in slot.sources)


class Drawing:
    def __init__(self, sheets):
        versions = defaultdict(list)
        for sheet in sorted(sheets, key=lambda s: (s.document.created_at, s.pk), reverse=True):
            versions[canonical(sheet.data['title'].get('revision', ''))].append(sheet)
        # Receipt order only. No engineering release or revision precedence is inferred.
        self.versions = [Revision(group) for group in versions.values()]

    def version_for(self, sheet):
        return next(v for v in self.versions if sheet in v.sources)


def register(sheets):
    groups = defaultdict(list)
    for sheet in sheets:
        groups[key_for(sheet)].append(sheet)
    return {key: Drawing(group) for key, group in groups.items()}


def compare_versions(before, after):
    """Align only by printed sheet number. Absent sheets are gaps in the holdings."""
    a, b = ({slot.number: slot for slot in version.slots if slot.number} for version in (before, after))
    for n in sorted(a.keys() | b.keys()):
        left, right = a.get(n), b.get(n)
        pair = {'number': n, 'before_id': left.primary.pk if left else None,
                'after_id': right.primary.pk if right else None}
        if not left or not right:
            yield dict(pair, status='only_before' if left else 'only_after')
        elif left.variants or right.variants:
            yield dict(pair, status='variants')
        elif left.different_readings or right.different_readings:
            yield dict(pair, status='conflicting_readings')
        else:
            for group, label, field, old, new, anchor in compare(left.primary, right.primary):
                yield dict(pair, status='changed', group=group, label=label, field=field,
                           before=old, after=new, path=anchor)
    for version, side in ((before, 'before_id'), (after, 'after_id')):
        for slot in version.slots:
            if slot.number is None:
                yield {'number': None, side: slot.primary.pk, 'status': 'unmatched'}
