"""Original-line substring search for the combined asset lookup page."""
from __future__ import annotations

import re

from django.db import connections, transaction
from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.expressions import RawSQL
from django.db.models.functions import StrIndex, Substr

_TAG = re.compile(r"<[^>]+>")
_HEADING = re.compile(r"^#+\s+(.*)$")


def line_rows(name, markdown):
    # Row zero indexes the filename and marks the current text as indexed.
    yield 0, name, name.lower() if markdown else "", ""
    section = ""
    for number, raw in enumerate(markdown.split("\n"), 1):
        clean = _TAG.sub("", raw).strip()
        if not clean:
            continue
        heading = _HEADING.match(raw)
        if heading:
            section = _TAG.sub("", heading[1]).strip()
        # Keep headings for neighboring context, but don't return them as text hits.
        yield number, clean, "" if heading else clean.lower(), section


def insert_lines(cursor, document_id, name, markdown):
    rows = ((document_id, *row) for row in line_rows(name, markdown))
    cursor.executemany(
        "INSERT INTO kb_documentsearchline (document_id,number,text,folded,section) VALUES (%s,%s,%s,%s,%s)",
        rows,
    )


def index_if_missing(doc_id, using):
    from .models import Document, DocumentSearchLine

    # The update trigger invalidates old lines in the same transaction as the
    # source change, including QuerySet.update and non-ORM writers.
    with transaction.atomic(using=using):
        if DocumentSearchLine.objects.using(using).filter(document_id=doc_id, number=0).exists():
            return
        row = (Document.objects.using(using).filter(pk=doc_id, status=Document.Status.COMPLETED)
               .values_list("pk", "original_name", "md_content").first())
        if row:
            with connections[using].cursor() as cursor:
                pk, name, markdown = row
                insert_lines(cursor, pk.hex, name, markdown)


def document_saved(sender, instance, using, update_fields, **kwargs):
    if update_fields is not None and not {"md_content", "status", "original_name"}.intersection(update_fields):
        return
    if instance.status == instance.Status.COMPLETED:
        index_if_missing(instance.pk, using)


def _trigram_filter(text, using):
    # Python/SQLite installations without FTS5 still use the same stored lines
    # and literal Unicode matching. Avoid cached capability state across restores.
    if len(text) < 3 or "\x00" in text:
        return None
    with connections[using].cursor() as cursor:
        cursor.execute("SELECT 1 FROM sqlite_master WHERE name='kb_search_insert'")
        if cursor.fetchone() is None:
            return None
    # detail=none only stores row membership. Narrow the candidate set with a
    # few required trigrams, then verify the entire substring against folded.
    positions = [0, (len(text) - 3) // 2, len(text) - 3]
    grams = dict.fromkeys(text[start:start + 3] for start in positions)
    expression = " AND ".join('"' + gram.replace('"', '""') + '"' for gram in grams)
    return RawSQL("SELECT rowid FROM kb_search_trigrams WHERE kb_search_trigrams MATCH %s", [expression])


def _format_hit(row, query, context):
    name = row["document__original_name"]
    number = row["number"]
    entry = {"doc_id": str(row["document_id"]), "doc_name": name, "kb_name": row["document__kb__name"],
             "line_no": number, "section": row["section"], "context": context}
    if number == 0:
        return {**entry, "snippet": f"文件名匹配: {name}", "highlight": query,
                "highlight_short": query, "match_type": "filename"}
    line = row["text"]
    index = line.lower().index(query.lower())
    start = max(0, index - 30)
    end = min(len(line), index + len(query) + 30)
    snippet = ("…" if start else "") + line[start:end] + ("…" if end < len(line) else "")
    return {**entry, "snippet": snippet, "highlight": snippet.strip("…"),
            "highlight_short": line[max(0, index - 10):index + len(query) + 10], "match_type": "content"}


def search_documents(query, documents, limit):
    from .models import DocumentSearchLine

    query = query.strip()
    if not query or limit < 1:
        return []
    lines = DocumentSearchLine.objects.using(documents.db)
    ready = lines.filter(document_id=OuterRef("pk"), number=0)
    # Bulk imports can bypass the post-save hook. Repair only missing indexes;
    # the migration already indexes historical completed documents.
    missing = documents.filter(~Exists(ready)).order_by().values_list("pk", flat=True)
    while batch := list(missing[:100]):
        for pk in batch:
            index_if_missing(pk, documents.db)

    allowed_lines = lines.filter(document__in=documents.order_by().values("pk"))
    hits = allowed_lines
    needle = query.lower()
    candidates = _trigram_filter(needle, documents.db)
    if candidates is not None:
        hits = hits.filter(pk__in=candidates)
    hits = list(hits.alias(position=StrIndex(F("folded"), Value(needle))).filter(position__gt=0)
                .order_by("-document__created_at", "document_id", "number")
                .values("document_id", "document__original_name", "document__kb__name", "number", "text", "section")[:limit])
    nearby = Q(pk__in=[])
    for row in hits:
        if row["number"]:
            nearby |= Q(document_id=row["document_id"], number__range=(max(1, row["number"] - 2), row["number"] + 2))
    context_lines = {(doc_id, n): text for doc_id, n, text in
                     allowed_lines.filter(nearby).values_list("document_id", "number", Substr("text", 1, 300))}
    result = []
    for row in hits:
        context = [context_lines.get((row["document_id"], n)) for n in range(max(1, row["number"] - 2), row["number"] + 3)]
        result.append(_format_hit(row, query, "\n".join(filter(None, context))[:300] if row["number"] else ""))
    return result
