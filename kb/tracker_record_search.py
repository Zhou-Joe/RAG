"""Bounded, document-ID scoped retrieval for the fields of exactly one tracker record."""
from dataclasses import dataclass
import threading
from uuid import UUID

from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.functions import Greatest, Lower, StrIndex, Substr

from .models import ChunkProvenance, Document, DocumentSearchLine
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
    report_line: int | None = None
    position: int | None = None
    visual: bool = False
    method: str = ""

    def preview(self, handle):
        return {"id":handle,"document":self.doc,"name":self.name,"preview":self.text[:120],
                **({"page":self.page} if self.page else {}),"located_by":self.method}


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError,TypeError,AttributeError):
        raise ValueError(UNAVAILABLE) from None


class RecordSearch:
    def __init__(self, *, report_lines=None, local_doc=None):
        self.hits = {}
        self.by_identity = {}
        self.report_lines = tuple(report_lines) if report_lines is not None else None
        self.local_doc = str(local_doc)
        self.report_text = "\n".join(line.text for line in self.report_lines) if self.report_lines is not None else ""
        self.page_vectors = {}
        self.thumbnail_count = 0

    def remember(self, hit):
        identity = (hit.source,hit.doc,hit.chunk,hit.line,hit.report_line,hit.position,hit.page,hit.visual,hit.text)
        if identity not in self.by_identity:
            if len(self.hits)>=180: raise ValueError("已达到本条记录的候选数量上限，请使用已有片段。")
            key = f"C{len(self.hits)+1}"
            self.by_identity[identity] = key
            self.hits[key] = hit
        return self.by_identity[identity]

    def checked_hit(self, key, source, documents):
        hit = self.hits.get(key) if isinstance(key,str) else None
        if hit is None or hit.source!=source or not documents.filter(pk=hit.doc).exists():
            raise ValueError("候选片段不属于本次选定的来源。")
        return hit

    def report_only(self, source):
        return source=="R" and self.report_lines is not None

    def from_rows(self, rows, source, authorized, *, visual=False):
        prov = {p.chunk_id:p for p in ChunkProvenance.objects.filter(
            chunk_id__in=[r.get("chunk_id") for r in rows if r.get("chunk_id")])}
        hits = []
        for row in rows:
            slug, name, doc = row.get("kb_slug"),row.get("source"),str(row.get("doc_id") or "")
            if not doc or authorized.get(slug,{}).get(name)!=doc: continue
            cid = row.get("chunk_id") or ""
            p = prov.get(cid)
            if p and str(p.document_id)!=doc: continue
            page = p.page_start+1 if p else None
            if visual and row.get("type")=="image" and row.get("page_block") and type(row.get("page_index")) is int:
                index = row["page_index"]
                if cid!=f"page-{doc}-{index}" or index<0: continue
                page = index+1
            image = row.get("type")=="image"
            body = str(row.get("text") or "").strip()
            if not body or (image and (not visual or not page)): continue
            if self.report_only(source):
                # Two reports can start on the same page. A matching page alone does not authorize text.
                pages = {line.page for line in self.report_lines}
                if page is not None and page not in pages: continue
                if not image and (body not in self.report_text or (p and p.page_end+1 not in pages)): continue
                if image and page not in pages: continue
            hits.append(Hit(source,doc,name,slug,body[:2400],cid,page,visual=image,method="image_vector" if image else row.get("via","hybrid")))
        return hits

    def find(self, source, documents, query, *, visual=False):
        query = term(query,required=True)
        docs = documents.exclude(row_documents_q())
        other = Document.objects.filter(kb_id=OuterRef("kb_id"),original_name=OuterRef("original_name")).exclude(pk=OuterRef("pk"))
        indexed = docs.filter(chunk_count__gt=0).filter(~Exists(other))
        if visual:
            indexed = docs.filter(Q(chunk_count__gt=0)|Q(page_embed=True)).filter(~Exists(other))
        selection = {}
        for slug,name,pk in indexed.order_by().values_list("kb__slug","original_name","pk").iterator():
            selection.setdefault(slug,{})[name] = str(pk)
        hits = []
        if selection:
            from .retriever import search_folder
            with RECORD_MODEL_SLOT:
                rows = search_folder(list(selection),query,k=5,selected_documents=selection,include_images=visual,
                                     include_graph=False,rerank_enabled=not self.report_only(source))
            hits = self.from_rows(rows,source,selection,visual=visual)
        if self.report_only(source):
            local = docs.filter(pk=self.local_doc).values_list("original_name","kb__slug").first()
            if local:
                for i,line in enumerate(self.report_lines):
                    if query.casefold() in line.text.casefold():
                        start = max(0,line.text.casefold().find(query.casefold())-260)
                        hits.insert(0,Hit(source,self.local_doc,*local,line.text[start:start+980],page=line.page,report_line=i,method="report_text"))
                        break
        elif not hits or not visual:
            hits.extend(self.literal(source,docs,query))
            if not hits and not visual:
                from .keyword_index import query_terms
                terms = sorted((t for t in query_terms(query) if len(t)>1 and t.casefold()!=query.casefold()),key=len,reverse=True)
                for t in terms[:2]:
                    hits.extend(self.literal(source,docs,t))
                    if hits: break
        # Keep strong semantic matches and an exact hit even when there are many vector results.
        if visual:
            hits = sorted(hits,key=lambda h:(not h.visual,h.page is None))[:8]
        else:
            exact = next((h for h in hits if h.method=="literal"),None)
            hits = hits[:4] + ([exact] if exact and exact not in hits[:4] else [])
        return list(dict.fromkeys(hits))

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
        if direction not in ("prev","next","both") or hit.visual:
            raise ValueError("请选择已找到的文字片段及 prev、next 或 both。")
        if not docs.filter(pk=hit.doc,kb__slug=hit.slug,original_name=hit.name).exists(): raise ValueError(UNAVAILABLE)
        steps = [-1,1] if direction=="both" else [-1] if direction=="prev" else [1]
        if hit.report_line is not None:
            return [Hit(hit.source,hit.doc,hit.name,hit.slug,self.report_lines[i].text[:2400],
                        page=self.report_lines[i].page,report_line=i,method="adjacent")
                    for step in steps if 0<=(i:=hit.report_line+step)<len(self.report_lines)]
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
        if Document.objects.filter(kb__slug=hit.slug,original_name=hit.name).exclude(pk=hit.doc).exists():
            return []
        from .keyword_index import adjacent_chunks
        rows = adjacent_chunks(hit.slug,hit.name,hit.chunk,direction,anchor_text=hit.text)
        for row in rows: row.update(kb_slug=hit.slug,source=hit.name,doc_id=hit.doc,via="adjacent")
        return self.from_rows(rows,hit.source,{hit.slug:{hit.name:hit.doc}})

    def suggest_pages(self, source, doc, query, hits, allowed, *, excluded=()):
        """Rank candidate original pages. Missing a page from this bounded search never establishes absence."""
        from .pdf_pages import PdfPages
        if not doc.file or doc.file_type!="pdf": raise ValueError("这份参考没有可用的 PDF 原件。")
        with PdfPages(doc.file.path) as pdf:
            first,last = allowed or (1,len(pdf))
            if not 1<=first<=last<=len(pdf): raise ValueError("报告页码范围无效。")
            begin,end = first,last
            while begin<=end and begin in excluded: begin+=1
            while begin<=end and end in excluded: end-=1
            if begin>end: return [],(first,last)
            matched = [h for h in hits if h.doc==str(doc.pk) and h.page and begin<=h.page<=end and h.page not in excluded]
            indexed = [h for h in matched if h.visual]
            if indexed:
                return list(dict.fromkeys((h.page,"image_vector") for h in indexed))[:4],(first,last)
            # OCR may omit the very mark being sought. Include non-text candidates as well.
            guesses = [p for p in dict.fromkeys([*(h.page for h in matched[:2]),end,begin,(begin+end)//2]) if p not in excluded][:5]
            ranked = self.rank_thumbnails(doc,query,pdf,guesses)
            if ranked:
                return [(page,"sampled_image_vector") for page in ranked],(first,last)
            return [(page,"candidate_only") for page in guesses],(first,last)

    def rank_thumbnails(self, doc, query, pdf, pages):
        from .pipeline import _embeddings, supports_image_embedding
        import base64
        import logging
        import math
        try:
            ef = _embeddings()
            if not supports_image_embedding(ef): return []
            missing = [p for p in pages if (doc.pk,p) not in self.page_vectors][:max(0,8-self.thumbnail_count)]
            if missing:
                self.thumbnail_count += len(missing)
                for start in range(0,len(missing),2):
                    batch = missing[start:start+2]
                    inputs = [[{"type":"image","image":"data:image/jpeg;base64,"+
                               base64.b64encode(pdf.render(p-1,image_format="JPEG",max_side=640)).decode("ascii")}] for p in batch]
                    with RECORD_MODEL_SLOT:
                        vectors = ef.embed_contents(inputs)
                    for p,vec in zip(batch,vectors): self.page_vectors[(doc.pk,p)] = vec
            if not any((doc.pk,p) in self.page_vectors for p in pages): return []
            with RECORD_MODEL_SLOT:
                needle = ef.embed_query(query)
            def cosine(vec):
                if len(vec)!=len(needle): return -2
                denom = math.sqrt(sum(v*v for v in vec)*sum(v*v for v in needle))
                return sum(x*y for x,y in zip(needle,vec))/denom if denom else -2
            return sorted((p for p in pages if (doc.pk,p) in self.page_vectors),key=lambda p:cosine(self.page_vectors[doc.pk,p]),reverse=True)
        except Exception:
            logging.getLogger(__name__).warning("Tracker page embedding unavailable for document %s",doc.pk)
            return []
