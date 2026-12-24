"""Bounded, permission-scoped tracker headers for the selected knowledge base."""
import json
import logging
from functools import wraps
from inspect import signature
from threading import Lock

from django.db import DatabaseError
from django.db.models import Exists, OuterRef, Q

from .active_fields import shows_all_fields, visible_fields
from .models import KbTracker, TrackerSheet
from .tracker_sheets import FIELD_TYPES, business_date_field, readable_sheets


logger = logging.getLogger(__name__)

HEADER_CHARS = 4000
TURN_HEADER_CHARS = 10000
TABLES_PER_HEADER = 3


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tracker_headers(kb, scope, budget=HEADER_CHARS):
    """Use the same current design as tracker_lookup. Never query a row or include an extraction prompt."""
    designs = TrackerSheet.objects.filter(tracker_id=OuterRef("pk"))
    trackers = (KbTracker.objects.filter(~Q(fields=[]) | Exists(designs), enabled=True, kb__in=scope)
                .select_related("kb__parent", "kb__archive_policy").order_by("pk"))
    own = trackers.filter(kb=kb).first()
    if own:
        tables = [own]
    elif kb.is_folder:
        tables = list(trackers.filter(kb__parent=kb)[:TABLES_PER_HEADER + 1])
    elif kb.parent_id:
        tables = list(trackers.filter(kb_id=kb.parent_id)[:1])
    else:
        return None
    result = {"tables": [], "more_tables": len(tables) > TABLES_PER_HEADER}
    for table in tables[:TABLES_PER_HEADER]:
        owner = table.kb
        inherited = kb.parent_id == owner.pk
        # A restricted child can have a narrower whitelist than its parent.
        child_labels = set(visible_fields(kb, table)) if inherited and not shows_all_fields(kb) else None
        by_project = getattr(getattr(owner, "archive_policy", None), "registry", False)
        sheet = None if by_project else next(readable_sheets(TrackerSheet.objects.filter(tracker=table)), None)
        if sheet and child_labels is not None:
            if (sheet.definition["source"] != "records" or
                    any(f["label"] not in child_labels for f in sheet.definition["fields"])):
                sheet = None
        if sheet:
            spec = sheet.definition
            columns = {f["label"]:f.get("type", "text") for f in spec["fields"]}
            entry = {"kb_slug":owner.slug, "source":"current_sheet", "name":spec["name"], "grain":spec["grain"]}
            if date := business_date_field(spec):
                entry["date_field"] = date
        else:
            labels = visible_fields(owner, table)
            types = {f["label"]:f["type"] for f in table.fields if isinstance(f, dict)
                     and isinstance(f.get("label"), str) and f.get("type") in FIELD_TYPES}
            columns = {k:types.get(k) for k in labels if child_labels is None or k in child_labels}
            entry = {"kb_slug":owner.slug, "source":"tracker"}
            if by_project:
                entry["grain"] = "每行一个归档项目，子表列出项目下的明细"
        from .tracker_subtables import available_details, inherited_fields, specs
        details = [f for f in available_details(table) if child_labels is None or f["label"] in child_labels]
        if not sheet:
            for field in specs(table.fields):
                columns.pop(field["label"], None)
        if not columns and not details:
            continue
        entry.update(field_count=len(columns), fields={})
        result["tables"].append(entry)
        if details:
            inherited = [k for k in inherited_fields(table) if child_labels is None or k in child_labels]
            index = []
            for field in details:
                date_field = field.get("date_field", "")
                descriptor = {"name": field["label"],
                              "fields": {c["label"]: c["type"] for c in field["fields"]},
                              "inherits": inherited}
                if date_field in inherited:
                    descriptor["date_field"] = date_field
                index.append(descriptor)
            entry["subtables"] = index
            if len(packed(result)) + 120 > budget:
                entry["subtables"] = [{"name":f["label"]} for f in details]
                if len(packed(result)) + 120 > budget:
                    del entry["subtables"]
                    entry["has_subtables"] = True
        # Leave room for the paging hint, even for a single extremely wide raw tracker.
        used = len(packed(result)) + 40
        if used > budget:
            result["tables"].pop()
            result["more_tables"] = True
            break
        for name, kind in columns.items():
            size = len(packed(name)) + len(packed(kind)) + 1 + bool(entry["fields"])
            if used + size > budget:
                entry["next_field_offset"] = len(entry["fields"])
                break
            entry["fields"][name] = kind
            used += size
    return result if result["tables"] else None


class SelectedTrackerHeaders:
    """Send schema once per library in a turn, on selection. Multiple tools can run in parallel."""

    def __init__(self, scope):
        self.scope = scope
        self.first_tracker = ""
        self.seen = set()
        self.remaining = TURN_HEADER_CHARS
        self.lock = Lock()

    def for_prompt(self, kb):
        try:
            schema = tracker_headers(kb, self.scope)
        except (DatabaseError, ValueError, KeyError, TypeError):
            logger.warning("Tracker headers unavailable for selected library %s", kb.pk, exc_info=True)
            return None
        if schema:
            self.remaining -= len(packed(schema))
        self.seen.add(kb.slug)
        return schema

    def on_tool(self, fn):
        # Resolve postponed annotations against the original tool's globals before wrapping.
        params = signature(fn, eval_str=True)
        @wraps(fn)
        def with_headers(*args, **kwargs):
            result = fn(*args, **kwargs)
            slug = params.bind_partial(*args, **kwargs).arguments.get("kb_slug")
            if not slug or not isinstance(result, (str, list)):
                return result
            with self.lock:
                if slug in self.seen or self.remaining < 450:
                    return result
            from .rag_selection import MAX_RESPONSE_CHARS
            # Multimodal results can have image blocks. Only their text counts here.
            if isinstance(result, list):
                index = next((i for i, part in enumerate(result) if isinstance(part, dict)
                              and part.get("type") == "text" and isinstance(part.get("text"), str)), None)
                if index is None:
                    return result
                content = result[index]["text"]
                width = sum(len(part.get("text","")) for part in result if isinstance(part, dict) and part.get("type") == "text")
            else:
                content, width = result, len(result)
            with self.lock:
                budget = min(HEADER_CHARS, self.remaining, MAX_RESPONSE_CHARS - width - 50)
                if slug in self.seen or budget < 450:
                    return result
                try:
                    payload = json.loads(content) if content.lstrip().startswith("{") else None
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and ("error" in payload or payload.get("budget_exhausted")):
                    return result
                try:
                    kb = self.scope.select_related("parent").filter(slug=slug).first()
                    schema = tracker_headers(kb, self.scope, budget) if kb else None
                except (DatabaseError, ValueError, KeyError, TypeError):
                    logger.warning("Tracker headers unavailable for tool %s", fn.__name__, exc_info=True)
                    return result
                if schema is None:
                    if kb and budget == HEADER_CHARS:
                        self.seen.add(slug)
                    return result
                text = (packed({**payload, "tracker_headers":schema}) if isinstance(payload, dict)
                        else content + "\ntracker_headers " + packed(schema))
                if width - len(content) + len(text) > MAX_RESPONSE_CHARS:
                    return result
                self.seen.add(slug)
                self.remaining -= len(packed(schema))
            if isinstance(result, str):
                return text
            return [({**part, "text":text} if i == index else part) for i, part in enumerate(result)]
        with_headers.__signature__ = params
        with_headers.__annotations__ = {k:p.annotation for k,p in params.parameters.items()
                                        if p.annotation is not p.empty}
        if params.return_annotation is not params.empty:
            with_headers.__annotations__["return"] = params.return_annotation
        return with_headers
