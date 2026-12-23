"""EnGenie reads derived values with independent, revocable source references."""
import json

from django.urls import reverse

from .active_fields import shows_all_fields
from .archive import KINDS, documents, project_info, projects_for_reader, root, visible_projects
from .models import ArchiveRecord, KnowledgeBase
from .publication import digest


def _chunks(record, doc, sheet=None, *, project_ids=()):
    """Do not append generated readings to original OCR or claim an OCR passage contains them."""
    if sheet:
        from .drawing_reader import document_text
        from .pipeline import _document_text_chunks
        parts, _ = _document_text_chunks(doc, document_text([sheet])[0], doc.original_name)
        values = [(sheet.page, part.page_content) for part in parts]
    else:
        owned = [p for p in record.projects.all() if p.kb_id == root(doc).pk and p.pk in project_ids]
        header = {"source": doc.original_name, "kind": record.kind, "projects": [p.name for p in owned],
                  "warnings": record.result.get("warnings", [])}
        if len(owned) == 1 and project_info(owned[0]):
            header["project_info"] = project_info(owned[0])
        elif len(owned) > 1:
            header["project_details"] = [{"id": p.pk, "name": p.name, "info": project_info(p)} for p in owned]
        sections = list(record.result.get("sections", []))
        if not sections and not record.sheets.all():
            sections = record.result.get("parts", [])
        for sheet in record.sheets.all():
            title = sheet.data["title"]
            sections.append({"page": sheet.page, "kind": "drawing", "drawing": title.get("drawing"),
                             "revision": title.get("revision"), "title": title.get("title"), "sheet_id": sheet.pk})
        values = [(section.get("page"), json.dumps({**header, "reading": section}, ensure_ascii=False))
                  for section in sections or [{}]]
    for index, (page, text) in enumerate(values):
        ref = {"part": index, "sheet": sheet.pk if sheet else 0, "digest": digest(text),
               "version": (sheet if sheet else record).updated_at.isoformat()}
        yield {"archive_source": ref, "text": text, "page_label": str(page or ""),
               "section": "AI · " + KINDS[record.kind], "source": doc.original_name,
               "doc_id": str(doc.pk), "kb_slug": doc.kb.slug}


def reader_projects(doc, user):
    from .access import kb_q
    kb = root(doc)
    docs = documents(kb, KnowledgeBase.objects.filter(kb_q(user)))
    return set(visible_projects(kb, docs).filter(records__document=doc).values_list("pk", flat=True))


def current(doc, ref, text=None, *, user=None, allowed=None):
    if (not isinstance(ref, dict) or type(ref.get("sheet")) is not int or type(ref.get("part")) is not int
            or not shows_all_fields(doc.kb) or doc.uses_spreadsheet_rows):
        return False
    record = ArchiveRecord.objects.filter(document=doc, status="ready").first()
    if not record or record.source_digest != digest(doc.md_content):
        return False
    sheet = None
    project_ids = ()
    if ref["sheet"]:
        sheet = record.sheets.filter(pk=ref["sheet"], document=doc).first()
        if not sheet:
            return False
    elif user is not None:
        project_ids = reader_projects(doc, user)
    elif allowed is not None:
        projects = projects_for_reader(root(doc), allowed)
        project_ids = set(projects.filter(records=record).values_list("pk", flat=True))
    return any(row["archive_source"] == ref and (text is None or row["text"] == text)
               for row in _chunks(record, doc, sheet, project_ids=project_ids))


def drawing_parts(sheet):
    doc = sheet.document
    record = doc.archive_record
    if record.status != "ready" or record.source_digest != digest(doc.md_content):
        return []
    return list(_chunks(record, doc, sheet))


def lookup_tool(libraries, allowed, selection):
    def archive_lookup(kb_slug: str, query: str | None = "", kind: str | None = "", offset: int | None = 0) -> str:
        """在手册库按已归档项目名、项目信息表里该项目的各项信息（地点、工期、供应商等）、文件名、设备号或字段关键词查预读取结果。kind 可选 manual、inspection、
        certificate、drawing、photo、spreadsheet、other。按 next_offset 翻页。仅作线索，需核实原件。"""
        from .drawing_tools import _evidence
        from .source_focus import archive_regions, drawing_page
        lib = libraries.filter(slug=kb_slug, archive_policy__isnull=False).first()
        query = "" if query is None else query
        kind = "" if kind is None else kind
        offset = 0 if offset is None or offset == "" else offset
        if isinstance(offset, str) and len(offset) <= 20 and offset.strip().isdecimal():
            offset = int(offset)
        if isinstance(kind, str):
            kind = kind.strip().casefold()
            aliases = {label: key for key, label in KINDS.items()}
            aliases.update({key + "s": key for key in KINDS if key not in ("mixed", "other")})
            kind = aliases.get(kind, kind)
        if (not lib or not allowed(lib) or type(offset) is not int or offset < 0
                or not isinstance(query, str) or not isinstance(kind, str) or kind and kind not in KINDS):
            return json.dumps({"error": "请选择可读的手册库及有效类型。"}, ensure_ascii=False)
        docs = documents(lib, libraries).filter(archive_record__status="ready").select_related(
            "kb__parent", "archive_record").prefetch_related("archive_record__projects", "archive_record__sheets")
        project_ids = set(projects_for_reader(lib, allowed, libraries).values_list("pk", flat=True))
        terms = query.casefold().split()
        rows, output = [], []
        seen = 0
        for doc in docs.order_by("pk").iterator(chunk_size=50):
            if not allowed(doc.kb) or doc.uses_spreadsheet_rows or not shows_all_fields(doc.kb):
                continue
            record = doc.archive_record
            if record.source_digest != digest(doc.md_content):
                continue
            for row in _chunks(record, doc, project_ids=project_ids):
                item = json.loads(row["text"])
                if kind and kind not in (record.kind, item["reading"].get("kind")):
                    continue
                if not all(term in row["text"].casefold() for term in terms):
                    continue
                seen += 1
                if seen <= offset:
                    continue
                if len(rows) >= 6 or (rows and sum(len(r["text"]) for r in rows)+len(row["text"]) > 16000):
                    break
                item["url"] = reverse("kb:document_html", args=[doc.pk]) + "?page=" + (row["page_label"] or "1")
                reading = item['reading']
                if reading.get('sheet_id'):
                    sheet = next((s for s in record.sheets.all() if s.pk == reading['sheet_id']), None)
                    if sheet:
                        row['source_page'] = drawing_page(sheet)
                else:
                    refs = archive_regions(row['archive_source'], reading)
                    if refs:
                        row['source_regions'] = refs
                rows.append(row)
                output.append(item)
            if seen > offset + len(rows):
                break
        result = {"records": output, "next_offset": offset+len(rows) if seen > offset+len(rows) else None,
                  "notice": "项目关联与 AI 预读取仅供检索。请核实原文、页次、单位和适用范围。"}
        if rows:
            evidence = _evidence(selection, rows, query)
            if "error" in evidence:
                return json.dumps(evidence, ensure_ascii=False)
            result.update(evidence)
        return json.dumps(result, ensure_ascii=False)
    return archive_lookup
