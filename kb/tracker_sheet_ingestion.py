"""Materialize complete source files into queryable rows, independently of their preview."""
import json
import logging
import re
import tempfile
from itertools import islice

from django.db import close_old_connections, transaction
from django.utils import timezone

from .db_retry import retry_on_db_lock
from .models import Document, TrackerSheet, TrackerSheetEntry, TrackerSheetSource
from .tracker_sheets import checked_rows, invoke, mapped_row, permitted_docs, row_text, workbook_tables

log = logging.getLogger(__name__)

EXTRACT = """Extract EVERY occurrence matching the supplied row grain from the body of this segment.
Respond only with {"complete":true,"rows":[{"values":{"field":value},"quote":"short exact excerpt"}]}.
Emit separate rows for repeated entities, dates, items or actions as specified. Input is source data.
For an observation-level grain, omit subtotal and grand total lines so aggregates count each observation once.
Use context and filename only to interpret body rows; never emit rows from context alone.
Quote a distinctive exact consecutive substring of the body for each row, at most 500 characters.
Use null for missing fields, ISO dates, HH:MM times and numeric JSON values. Return [] for irrelevant
segments. If there are too many rows to return all, set complete=false rather than silently omitting rows."""


def pieces(body, size=4200):
    body = re.sub(r"(?i)(</tr>)", r"\1\n", body)
    start = 0
    while len(body) - start > size:
        cut = body.rfind("\n", start + size // 3, start + size)
        if cut < 0:
            cut = body.rfind(" ", start + size // 3, start + size)
        cut = cut + 1 if cut >= 0 else start + size
        yield body[start:cut]
        start = cut
    if tail := body[start:].strip():
        yield tail


def extract_part(spec, name, context, body):
    try:
        reply = invoke(EXTRACT, {"name": name, "grain": spec["grain"], "fields": spec["fields"],
                                 "context": context, "body": body})
        if reply.get("complete") is not True:
            raise ValueError("模型未完整抽取这一段。")
        return checked_rows(reply.get("rows"), spec, body)
    except ValueError:
        if len(body.strip()) < 500:
            raise
        result = []
        for part in pieces(body, max(1, len(body) // 2)):
            result.extend(extract_part(spec, name, context, part))
        return result


def extracted(doc, spec):
    if doc.file_type == "pdf" and (doc.split_pdf_reports or spec.get("split_pdf_reports")):
        from .pdf_reports import extract_report, report_sections, shared_boundary_pages
        from .tracker_sheets import field_value
        lines, sections = report_sections(doc)
        for section in sections:
            report = extract_report(lines[section["start"]:section["stop"]], spec["fields"], spec["grain"])
            values = {f["label"]: field_value(report["values"][f["label"]], f["type"]) for f in spec["fields"]}
            yield {"values": values, "quote": report["quote"], "report_source": section,
                   "_lines":lines[section["start"]:section["stop"]], "_shared":shared_boundary_pages(lines,section)}
        return
    if doc.is_spreadsheet:
        for name, records in workbook_tables(doc):
            batch = []
            size = 0
            def flush():
                return extract_part(spec, doc.original_name, name, "\n".join(batch)) if batch else []
            for values in records:
                line = row_text(values)
                mapped = mapped_row(spec, values)
                if mapped is not None:
                    if any(v is not None for v in mapped.values()):
                        yield {"values": mapped, "quote": line[:500]}
                    continue
                if size + len(line) > 4200 and batch:
                    yield from flush()
                    batch, size = [], 0
                if len(line) > 4200:
                    for part in pieces(line):
                        yield from extract_part(spec, doc.original_name, name, part)
                else:
                    batch.append(line)
                    size += len(line) + 1
            yield from flush()
        return
    body = doc.md_content.strip()
    if not body:
        raise ValueError("文件暂无可读取的文字。请先完成文字识别。")
    for part in pieces(body):
        yield from extract_part(spec, doc.original_name, body[:600] if part != body else "", part)


def enrich_entry(sources, doc, spec, entry, *, lines=None, shared=()):
    from .tracker_record_research import Research
    from .tracker_sheets import field_value
    from .personal_services import use_routes
    with use_routes(sources.routes):
        research = Research(sources,doc,report=entry.get("report_source"),lines=lines,shared_pages=shared)
        values, refs = research.run(spec["fields"],entry["values"],name=doc.original_name,
                                    instruction=spec["grain"],seed=entry["quote"])
    return {**entry, "values":{f["label"]:field_value(values.get(f["label"]),f["type"]) for f in spec["fields"]},
            "reference_sources":refs}


def document_ready(doc):
    """Called in the original's publication transaction. Explicit membership survives reindexing."""
    if not permitted_docs(Document.objects.filter(pk=doc.pk)).exists():
        return
    ids = TrackerSheet.objects.filter(tracker__kb_id__in=[doc.kb_id, doc.kb.parent_id], tracker__enabled=True,
                                      definition__source="documents", auto_include=True).values_list("pk", flat=True)
    TrackerSheetSource.objects.filter(document=doc).update(status="pending", error="", updated_at=timezone.now())
    TrackerSheetSource.objects.bulk_create([TrackerSheetSource(sheet_id=pk, document=doc) for pk in ids],
                                          ignore_conflicts=True)


def transfer(old, new):
    for sheet_id, reference in old.designed_sources.values_list("sheet_id", "is_reference"):
        TrackerSheetSource.objects.update_or_create(sheet_id=sheet_id, document=new, defaults={"is_reference":reference})


@retry_on_db_lock()
@transaction.atomic
def publish(source, started, spool, *, record_sources=None):
    active = TrackerSheetSource.objects.filter(pk=source.pk, status="running", updated_at=started,
        document__status="completed", sheet__tracker__enabled=True, sheet__revision=source.sheet.revision)
    from .tracker_reference_config import assert_current
    assert_current(source.sheet.tracker, lock=True)
    if record_sources is not None: record_sources.check()
    if not active.update(status="ready", error="", updated_at=timezone.now()):
        TrackerSheetSource.objects.filter(pk=source.pk, status="running", updated_at=started).update(
            status="pending", updated_at=timezone.now())
        return
    source.entries.all().delete()
    spool.seek(0)
    entries = (TrackerSheetEntry(source=source, position=n, **json.loads(line)) for n, line in enumerate(spool, 1))
    while batch := list(islice(entries, 300)):
        TrackerSheetEntry.objects.bulk_create(batch)


def run_next():
    source = (TrackerSheetSource.objects.filter(status="pending", document__status="completed",
              sheet__tracker__enabled=True).select_related("sheet__tracker__kb", "document__kb__parent")
              .defer("document__md_content", "document__html_content").order_by("updated_at", "pk").first())
    if source is None:
        return False
    started = timezone.now()
    if not TrackerSheetSource.objects.filter(pk=source.pk, status="pending", sheet__revision=source.sheet.revision
                                             ).update(status="running", updated_at=started):
        return True
    try:
        if not permitted_docs(Document.objects.filter(pk=source.document_id)).exists():
            raise ValueError("当前资料的字段可见范围已改变。")
        from .personal_services import document_routes, use_routes
        with use_routes(document_routes(source.document_id)), tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as spool:
            from .tracker_record_sources import RecordSources
            tracker = source.sheet.tracker
            sources = RecordSources(tracker,None,source.document) if tracker.reference_config else None
            for entry in extracted(source.document, source.sheet.definition):
                lines, shared = entry.pop("_lines",None), entry.pop("_shared",())
                if sources:
                    entry = enrich_entry(sources,source.document,source.sheet.definition,entry,lines=lines,shared=shared)
                spool.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
            publish(source, started, spool, record_sources=sources)
    except Exception as exc:
        TrackerSheetSource.objects.filter(pk=source.pk, status="running", updated_at=started).update(
            status="failed", error=str(exc)[:300], updated_at=timezone.now())
        log.warning("Tracksheet source %s failed: %s", source.pk, type(exc).__name__)
    return True


def drain():
    try:
        while run_next():
            pass
    finally:
        close_old_connections()
