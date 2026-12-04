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

    @property
    def key(self):
        return f"tracker:{self.kb.slug}" if self.tracker else "documents"


def document_scope(kb, user):
    return _scope_docs(kb, user).filter(kb__active_fields__isnull=True, kb__parent__active_fields__isnull=True)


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
        if prefix != "tracker" or not slug:
            raise Http404
        tables = tables.filter(kb__slug=slug)

    items = TrackerItem.objects.filter(tracker_id=OuterRef("pk"))
    designs = TrackerSheet.objects.filter(tracker_id=OuterRef("pk"), tracker__enabled=True)
    docs = _scope_docs(kb, user)
    records = TrackerRow.objects.filter(tracker_id=OuterRef("pk"), status=TrackerRow.Status.DONE).filter(
        Q(document__in=docs) | visible_items(docs) |
        Q(feed__kb_id=OuterRef("kb_id"), document__isnull=True, item__isnull=True))
    tables = list(tables.annotate(has_items=Exists(items), has_designs=Exists(designs),
                                 has_records=Value(False) if selected else Exists(records))
                  .filter(~Q(fields=[]) | Q(has_items=True) | Q(has_designs=True))
                  .select_related("kb__parent").order_by("kb__name", "pk"))
    sheets = {}
    designed = [t.pk for t in tables if t.has_designs]
    for sheet in readable_sheets(TrackerSheet.objects.filter(tracker_id__in=designed)):
        sheets.setdefault(sheet.tracker_id, sheet)
        if len(sheets) == len(designed):
            break
    sources = [AnalysisSource(t.kb, t, sheets.get(t.pk), t.has_records) for t in tables
               if t.fields or t.has_items or t.pk in sheets]
    sources.sort(key=lambda source: source.kb.pk != kb.pk)
    if selected and not menu:
        if not sources:
            raise Http404
        return sources[0], []

    document_source = None
    if shows_all_fields(kb) and (selected == "documents" or document_scope(kb, user).exists()):
        document_source = AnalysisSource(kb)
        sources.append(document_source)
    if selected:
        for source in sources:
            if source.key == selected:
                return source, sources
        raise Http404
    ready = next((s for s in sources if s.tracker and s.tracker.enabled and (s.sheet or s.has_records)), None)
    return ready or document_source or next(iter(sources), None), sources
