"""Resolve the data shown by a library's standalone analysis page."""
from dataclasses import dataclass

from django.db.models import Exists, OuterRef, Q, Value
from django.http import Http404

from . import access
from .active_fields import shows_all_fields
from .models import KbTracker, KnowledgeBase, TrackerItem, TrackerRow, TrackerSheet
from .tracker_items import visible_items
from .tracker_sheets import readable_sheets
from .views import _scope_docs


@dataclass(frozen=True)
class AnalysisSource:
    kb: KnowledgeBase
    tracker: KbTracker | None = None
    sheet: TrackerSheet | None = None
    has_records: bool = False
    archived: bool = False
    subtable: dict | None = None

    @property
    def key(self):
        if self.subtable:
            return f"subtable:{self.kb.slug}:{self.subtable['label']}"
        if self.archived:
            return f"sheet:{self.sheet.pk}" if self.sheet else f"raw:{self.kb.slug}"
        return f"tracker:{self.kb.slug}" if self.tracker else "documents"


def document_scope(kb, user):
    docs = _scope_docs(kb, user)
    if kb.is_folder:
        from .models import Document
        direct = kb.documents.filter(access.visible_q(user, "kb__")).exclude(
            status__in=[Document.Status.DISABLED, Document.Status.SUPERSEDED])
        docs = docs | direct
    return docs.filter(kb__active_fields__isnull=True, kb__parent__active_fields__isnull=True)


def analysis_sources(kb, user, selected="", *, menu=False):
    """Menu and API share a default. Explicit requests recheck the same library scope."""
    if selected == "documents" and not menu:
        if not shows_all_fields(kb):
            raise Http404
        return AnalysisSource(kb), []

    scope = Q(kb=kb)
    if kb.is_folder:
        scope |= Q(kb__parent=kb, kb__is_folder=False)
    enabled = Q(enabled=True)
    if access.can_manage_kb(user, kb):
        enabled |= Q(kb=kb)  # Managers can still inspect the folder's paused tracker.
    tables = KbTracker.objects.filter(scope, enabled, access.kb_q(user, "kb__"))
    if selected and selected != "documents" and not menu:
        prefix, _, slug = selected.partition(":")
        if prefix == "sheet" and slug.isascii() and slug.isdigit() and 0 < len(slug) <= 18:
            tables = tables.filter(sheets__pk=int(slug))
        elif prefix == "subtable" and ":" in slug:
            tables = tables.filter(kb__slug=slug.partition(":")[0], enabled=True)
        elif prefix in ("tracker", "raw") and slug:
            tables = tables.filter(kb__slug=slug)
        else:
            raise Http404

    items = TrackerItem.objects.filter(tracker_id=OuterRef("pk"))
    designs = TrackerSheet.objects.filter(tracker_id=OuterRef("pk"), tracker__enabled=True)
    docs = _scope_docs(kb, user)
    records = TrackerRow.objects.filter(tracker_id=OuterRef("pk"), status=TrackerRow.Status.DONE).filter(
        Q(document__in=docs) | visible_items(docs) |
        Q(feed__kb_id=OuterRef("kb_id"), document__isnull=True, item__isnull=True) |
        Q(feed__isnull=True, document__isnull=True, item__isnull=True, external_id__startswith="digest:"))
    from .tracker_items import active_record_rows
    records = active_record_rows(records)
    tables = list(tables.annotate(has_items=Exists(items), has_designs=Exists(designs),
                                 has_records=Value(False) if selected and not selected.startswith("raw:") else Exists(records))
                  .filter(~Q(fields=[]) | Q(has_items=True) | Q(has_designs=True))
                  .select_related("kb__parent", "kb__archive_policy").order_by("kb__name", "pk"))
    sheets = {}
    designed = [t.pk for t in tables if t.has_designs]
    registers = {t.pk for t in tables if getattr(getattr(t.kb, "archive_policy", None), "registry", False)}
    archives = []
    include_archives = menu or selected.startswith("sheet:")
    for sheet in readable_sheets(TrackerSheet.objects.filter(tracker_id__in=designed)):
        if sheet.tracker_id in sheets or sheet.tracker_id in registers:
            if include_archives:
                archives.append(AnalysisSource(sheet.tracker.kb, sheet.tracker, sheet, archived=True))
        else:
            sheets[sheet.tracker_id] = sheet
        if not include_archives and len(sheets) == len(designed):
            break
    sources = [AnalysisSource(t.kb, t, sheets.get(t.pk), t.has_records) for t in tables
               if t.fields or t.has_items or t.pk in sheets]
    sources.sort(key=lambda source: source.kb.pk != kb.pk)
    # Detail tables are explicit choices. They never replace the library default.
    if menu or selected.startswith("subtable:"):
        from .tracker_subtables import available_details
        details = [AnalysisSource(source.kb, source.tracker, subtable=spec)
                   for source in sources if source.tracker.enabled for spec in available_details(source.tracker)]
        sources.extend(details)
    # Raw rows and older readable designs are explicit choices only. Never
    # silently substitute a different sheet when a bookmarked one disappears.
    archives.extend(AnalysisSource(t.kb, t, archived=True) for t in tables
                    if t.pk in sheets and (t.fields or t.has_items or t.has_records))
    if selected.startswith("sheet:"):
        # A table can still be the newest design at the time of navigation.
        for choice in sources:
            if choice.sheet and selected == f"sheet:{choice.sheet.pk}":
                selected = choice.key
                break
    if selected and not menu:
        for choice in (*sources, *archives):
            if choice.key == selected:
                return choice, []
        raise Http404

    document_source = None
    if shows_all_fields(kb) and (selected == "documents" or document_scope(kb, user).exists()):
        document_source = AnalysisSource(kb)
        sources.append(document_source)
    sources.extend(archives)
    if selected:
        for source in sources:
            if source.key == selected:
                return source, sources
        raise Http404
    ready = next((s for s in sources if s.tracker and s.tracker.enabled and (s.sheet or s.has_records)), None)
    return ready or document_source or next(iter(sources), None), sources
