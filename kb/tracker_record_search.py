"""Retrieve citable passages inside an explicitly registered reference source."""
from dataclasses import dataclass
import threading
from uuid import UUID

from django.db.models import Exists, F, OuterRef, Value
from django.db.models.functions import Greatest, Lower, StrIndex, Substr

from .models import ChunkProvenance, DocumentSearchLine
from .spreadsheet_rows import row_documents_q
from .tracker_reference_config import UNAVAILABLE
from .tracker_reference_queries import term


# Local installations often serve chat, reranking and embeddings on the same GPU.
RECORD_MODEL_SLOT = threading.BoundedSemaphore(1)


@dataclass(frozen=True)
class Hit:
    source: str
    doc: str
    name: str
    slug: str
    text: str
    chunk: str = ""
    page: int | None = None
    line: int | None = None
    position: int | None = None
    method: str = ""


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError,TypeError,AttributeError):
        raise ValueError(UNAVAILABLE) from None


class RecordSearch:
    def from_rows(self, rows, source, authorized):
        prov = {p.chunk_id:p for p in ChunkProvenance.objects.filter(
            chunk_id__in=[r.get("chunk_id") for r in rows if r.get("chunk_id")])}
        hits = []
        for row in rows:
            slug, name, doc = row.get("kb_slug"),row.get("source"),str(row.get("doc_id") or "")
            allowed = authorized.get(slug, {}).get(name, ())
            if not doc or doc not in ([allowed] if isinstance(allowed, str) else allowed): continue
            cid = row.get("chunk_id") or ""
            p = prov.get(cid)
            if p and str(p.document_id)!=doc: continue
            page = p.page_start+1 if p else None
            body = str(row.get("text") or "").strip()
            if body and row.get("type") != "image":
                hits.append(Hit(source, doc, name, slug, body, cid, page, method=row.get("via", "hybrid")))
        return hits

    def find(self, source, documents, query):
        query = term(query,required=True)
        docs = documents.exclude(row_documents_q())
        indexed = docs.filter(chunk_count__gt=0)
        from .deletion_visibility import selected_sources
        selection = selected_sources(indexed.order_by().values_list("kb__slug", "original_name", "pk").iterator())
        hits = []
        if selection:
            from .retriever import search_folder
            with RECORD_MODEL_SLOT:
                rows = search_folder(list(selection), query, k=5, selected_documents=selection, include_graph=False)
            hits = self.from_rows(rows, source, selection)
        hits.extend(self.literal(source, docs, query))
        candidates = self.candidates(source, docs, query)
        if not hits and not candidates:
            from .keyword_index import query_terms
            terms = sorted((t for t in query_terms(query) if len(t)>1 and t.casefold()!=query.casefold()), key=len, reverse=True)
            for t in terms[:2]:
                hits.extend(self.literal(source, docs, t))
                if hits: break
        # Keep an exact identifier match as well as the strongest semantic matches.
        exact = next((h for h in hits if h.method == "literal"), None)
        hits = hits[:4] + ([exact] if exact and exact not in hits[:4] else [])
        return list(dict.fromkeys(hits + candidates))

    @staticmethod
    def candidates(source, docs, query):
        """Filename and heading hits locate originals even when no passage/vector mentions the ID."""
        named = docs.filter(original_name__icontains=query).order_by("original_name", "pk")
        hits = [Hit(source, str(pk), name, slug, name, line=0, method="filename")
                for pk, name, slug in named.values_list("pk", "original_name", "kb__slug")[:4]]
        # The normal line index deliberately leaves folded empty on headings.
        headings = (DocumentSearchLine.objects.filter(document__in=docs, number__gt=0, folded="",
                                                      text__icontains=query)
                    .order_by("document_id", "number").annotate(snippet=Substr("text", 1, 500)))
        hits.extend(Hit(source, str(pk), name, slug, text, line=n, method="heading")
                    for pk, name, slug, n, text in headings.values_list(
                        "document_id", "document__original_name", "document__kb__slug", "number", "snippet")[:4])
        return hits

    def literal(self, source, docs, query):
        # Don't rebuild missing OCR indexes from inside the extraction worker. Only fetch matching windows.
        marker = DocumentSearchLine.objects.filter(document_id=OuterRef("pk"),number=0)
        window = Greatest(Value(1),F("pos")-260)
        keys = ("document_id","document__original_name","document__kb__slug","number","snippet")
        indexed = (DocumentSearchLine.objects.filter(document__in=docs,number__gt=0,folded__contains=query.lower())
                   .annotate(pos=StrIndex("folded",Value(query.lower())),snippet=Substr("text",window,980))
                   .order_by("document_id","number").values_list(*keys)[:4])
        hits = [Hit(source,str(pk),name,slug,text,line=n,method="literal") for pk,name,slug,n,text in indexed if text]
        if len(hits)<4:
            fallback = (docs.filter(~Exists(marker),md_content__icontains=query)
                        .annotate(pos=StrIndex(Lower("md_content"),Lower(Value(query))))
                        .filter(pos__gt=0).annotate(start=window,snippet=Substr("md_content",window,980))
                        .order_by("pk").values_list("pk","original_name","kb__slug","start","snippet")[:4-len(hits)])
            hits.extend(Hit(source,str(pk),name,slug,text,position=start,method="literal")
                        for pk,name,slug,start,text in fallback if text)
        return hits

    def neighbours(self, hit, direction, docs):
        if direction not in ("prev","next","both"):
            raise ValueError("请选择已找到的文字片段及 prev、next 或 both。")
        if not docs.filter(pk=hit.doc,kb__slug=hit.slug,original_name=hit.name).exists(): raise ValueError(UNAVAILABLE)
        steps = [-1,1] if direction=="both" else [-1] if direction=="prev" else [1]
        if hit.position is not None:
            result = []
            for step in steps:
                pos = max(1,hit.position+step*980)
                if pos==hit.position: continue
                width = min(980,hit.position-pos) if step<0 else 980
                text = docs.filter(pk=hit.doc).values_list(Substr("md_content",pos,width),flat=True).first()
                if text: result.append(Hit(hit.source,hit.doc,hit.name,hit.slug,text,position=pos,method="adjacent"))
            return result
        if hit.line is not None:
            rows = DocumentSearchLine.objects.filter(document_id=hit.doc,number__gt=0)
            result = []
            for step in steps:
                qs = rows.filter(number__lt=hit.line).order_by("-number") if step<0 else rows.filter(number__gt=hit.line).order_by("number")
                row = qs.values_list("number",Substr("text",1,2400)).first()
                if row: result.append(Hit(hit.source,hit.doc,hit.name,hit.slug,row[1],line=row[0],method="adjacent"))
            return result
        from .keyword_index import adjacent_chunks
        rows = adjacent_chunks(hit.slug,hit.name,hit.chunk,direction,anchor_text=hit.text,document_id=hit.doc)
        for row in rows: row.update(kb_slug=hit.slug,source=hit.name,doc_id=hit.doc,via="adjacent")
        return self.from_rows(rows,hit.source,{hit.slug:{hit.name:hit.doc}})
