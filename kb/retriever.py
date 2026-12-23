"""多知识库检索封装。

每个 KB 有独立的 Chroma collection（persist_dir = data/chroma/<slug>/）。
"""
from __future__ import annotations

import contextlib
import errno
import logging
import math
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from django.conf import settings
from langchain_chroma import Chroma

from . import folder_vectors
from .search_coverage import report_gap
from .search_timing import counts, stage
from .config import config_read_scope, embedding_settings, retrieval_settings
from .pipeline import (
    CHROMA_LOCK,
    _chroma_collection_name,
    _embeddings,
    _kb_persist_dir,
    chroma_client,
    chroma_settings,
    closing_chroma,
)


def _file_limit():
    try:
        import resource
        limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        return None if limit == resource.RLIM_INFINITY else limit
    except (ImportError, AttributeError, OSError, ValueError):
        return None


# A Chroma client typically holds 10–12 descriptors. Budget 16 and leave at
# least half the soft limit for other users of the process (DB, HTTP, indexing).
_CLIENT_FDS = 16
_FD_DIR = "/dev/fd" if sys.platform == "darwin" else "/proc/self/fd" if sys.platform == "linux" else None


def _cache_size():
    limit = _file_limit()
    return 24 if limit is None else min(24, max(1, limit // (2 * _CLIENT_FDS)))


def _file_pressure():
    """Check live headroom only when opening a new index, under the cache lock."""
    limit = _file_limit()
    if limit is None or not _FD_DIR:
        return False
    try:
        available = limit - len(os.listdir(_FD_DIR))
    except OSError as exc:
        return exc.errno in (errno.EMFILE, errno.ENFILE)
    return available < _CLIENT_FDS + min(64, limit // 4)


# 进程级缓存：kb_slug -> Chroma，带上限的近似 LRU（末尾是最近使用）。Chroma 的
# Rust 后端在多线程下重复创建 PersistentClient 会触发 'RustBindingsAPI' object
# has no attribute 'bindings'，因此同一个库复用客户端实例、创建过程串行化。
# 但每个客户端常驻约 11 个文件句柄和若干线程：全站检索会挨个打开几百个库，
# 不设上限就把容器的 1024 个句柄用光（此后连登录页都 500）。超出上限时最久
# 未用的被关掉；正被租用（kb_vectorstore）的不会在查询途中被关。
_VS_CACHE_SIZE = _cache_size()
_VS_CACHE: "OrderedDict[str, _CachedStore]" = OrderedDict()
_VS_LOCK = CHROMA_LOCK
_VS_AVAILABLE = threading.Condition(_VS_LOCK)
_OPEN_WAIT_SECONDS = 2.0
# 缓存对应的 embedding 配置指纹（base_url + model）。设置页换了 embedding
# 端点/模型后指纹变化，缓存全部失效——否则运行中的服务会继续拿【旧模型】
# 编码查询向量去比【新模型】入库的向量，结果静默变成垃圾。
_EMB_FINGERPRINT: str | None = None


class _CachedStore:
    """缓存里的一个向量库客户端：in_use 是租约数；retired 的已让出缓存位，
    等租约还清（或立刻，若没人租）就关。"""

    __slots__ = ("store", "in_use", "retired", "generation")

    def __init__(self, store: Chroma):
        self.store, self.in_use, self.retired = store, 0, False
        self.generation = None


def _close_stores(clients: list) -> None:
    """关掉一批不再使用的 Chroma 客户端（调用方持 _VS_LOCK，与创建串行）。

    langchain 的 Chroma 包着 _client，裸 PersistentClient 自己就是客户端。
    Chroma 按目录记引用数，最后一个引用关掉时才真正停掉它的 System
    （sqlite 连接、Rust hnsw 段、线程）——别的客户端还在同一目录上工作时不受影响。
    """
    for client in clients:
        try:
            getattr(client, "_client", client).close()
        except Exception:
            pass


def _evict_idle_locked(*, reserve=0) -> list:
    """缓存超限时淘汰最久未用的空闲项（调用方持 _VS_LOCK），返回让出的客户端。"""
    stores: list = []
    while len(_VS_CACHE) + reserve > _VS_CACHE_SIZE:
        slug = next((slug for slug, cached in _VS_CACHE.items()
                     if cached.in_use == 0), None)
        if slug is None:
            break  # 全在用：先超着，等租约归还时再淘汰
        stores.append(_VS_CACHE.pop(slug).store)
    return stores


def _release(cached: _CachedStore) -> None:
    """归还一份租约；退役且无人再用的客户端此时关掉。"""
    with _VS_LOCK:
        cached.in_use -= 1
        close = [cached.store] if cached.retired and cached.in_use == 0 else []
        _close_stores(close + _evict_idle_locked())
        if cached.in_use == 0:
            _VS_AVAILABLE.notify_all()


def get_kb_vectorstore(kb_slug: str) -> Chroma:
    """打开指定 KB 的 Chroma 向量库（缓存实例，线程安全）。

    返回的实例只在紧随其后的一次本地查询里有保证；中间要跨远程调用（先嵌入
    再查询）或跨多条语句持有，用 kb_vectorstore() 租用。
    """
    global _EMB_FINGERPRINT
    with _VS_LOCK:
        e = embedding_settings()
        # 指纹含 key 哈希：只换 key（同端点同模型）时缓存也要失效，
        # 否则旧客户端持旧 key → 401 → 静默降级纯关键词
        import hashlib
        key_h = hashlib.sha256((e["api_key"] or "").encode()).hexdigest()[:8]
        fp = f"{e['base_url']}|{e['model']}|{e.get('dimensions')}|{key_h}"
        close: list = []
        if fp != _EMB_FINGERPRINT:
            _EMB_FINGERPRINT = fp
            # 在用的旧实例等租约归还再关
            for slug, stale in list(_VS_CACHE.items()):
                stale.retired = True
                _VS_CACHE.pop(slug)
                if stale.in_use == 0:
                    close.append(stale.store)
        cached = _VS_CACHE.get(kb_slug)
        if cached is None:
            # Free capacity *before* Chroma opens its files. In particular, a
            # full cache must not make it impossible to open its replacement.
            _close_stores(close + _evict_idle_locked(reserve=1))
            if _file_pressure():
                _close_stores(_evict_idle_locked(reserve=_VS_CACHE_SIZE))
                if _file_pressure():
                    # kb_vectorstore retries this same index after releasing the lock.
                    raise OSError(errno.EMFILE, "Insufficient headroom to open another vector index")
            cached = _CachedStore(Chroma(
                collection_name=_chroma_collection_name(kb_slug),
                embedding_function=_embeddings(cached=True),
                persist_directory=str(_kb_persist_dir(kb_slug)),
                client_settings=chroma_settings(),
            ))
            _VS_CACHE[kb_slug] = cached
        _VS_CACHE.move_to_end(kb_slug)
        return cached.store


@contextlib.contextmanager
def kb_vectorstore(kb_slug: str, opener=None, *, generation=None):
    """租用知识库的向量库客户端：with 块内它不会被缓存淘汰关闭。

    opener 默认是本模块的 get_kb_vectorstore；别的模块若自己 from-import 了它
    （以便打桩），把自己的名字传进来。取用与登记租约在同一把锁里完成。
    """
    with _VS_AVAILABLE:
        deadline = None
        while True:
            previous = _VS_CACHE.get(kb_slug)
            if generation is not None and previous is not None and generation != previous.generation:
                close_kb_vectorstore(kb_slug)
            try:
                store = (opener or get_kb_vectorstore)(kb_slug)
                break
            except OSError as exc:
                if exc.errno not in (errno.EMFILE, errno.ENFILE):
                    raise
                if deadline is None:
                    deadline = time.monotonic() + _OPEN_WAIT_SECONDS
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                # Let active readers return their leases. Non-Chroma files can
                # close without a notification, so also recheck periodically.
                _VS_AVAILABLE.wait(timeout=min(0.1, remaining))
        cached = _VS_CACHE.get(kb_slug)
        if cached is None or cached.store is not store:
            cached = None  # 打了桩：没有可登记的缓存项
        else:
            cached.in_use += 1
            cached.generation = generation
    try:
        yield store
    finally:
        if cached is not None:
            _release(cached)


def close_kb_vectorstore(kb_slug: str) -> None:
    """让指定库的客户端退出缓存并关掉（目录被改名/移走前调用）；有人租用时等归还再关。"""
    with _VS_LOCK:
        cached = _VS_CACHE.pop(kb_slug, None)
        close = []
        if cached is not None:
            cached.retired = True
            close = [] if cached.in_use else [cached.store]
        _close_stores(close)


def close_chroma_handles() -> None:
    """释放本进程持有的全部 Chroma 底层句柄（sqlite / Rust hnsw 段文件）。

    只清 _VS_CACHE 或只丢引用都不够：hnsw 段在 Rust 侧持有文件句柄，
    必须 System.stop()（Client.close() 在最后一个引用时同样触发）。
    Windows 上删除/移动 Chroma 目录前必须调用本函数，否则 WinError 32；
    Linux 无此约束，调用亦无害。
    """
    from chromadb.api.shared_system_client import SharedSystemClient
    with _VS_LOCK:
        instances = [cached.store for cached in _VS_CACHE.values()]
        _VS_CACHE.clear()
        _close_stores(instances)
        # 调用方可能仍握有裸 PersistentClient（如测试）：直接 stop 其 System
        for system in list(SharedSystemClient._identifier_to_system.values()):
            try:
                system.stop()
            except Exception:
                pass
        SharedSystemClient.clear_system_cache()


def reset_kb_collection(kb_slug: str) -> None:
    """Delete the collection through Chroma, never unlink an open SQLite file.

    Deleting/recreating the collection also resets its embedding dimension.
    Other collections and the database file remain intact.
    """
    from chromadb.errors import NotFoundError
    with folder_vectors.source_write(kb_slug), _VS_LOCK:
        cached = _VS_CACHE.pop(kb_slug, None)
        # 未缓存时走 chroma_client()：Settings 必须与其它调用点一致，
        # 否则同一目录上会抛「already exists ... with different settings」。
        client, own = (cached.store._client, False) if cached is not None else (chroma_client(kb_slug), True)
        try:
            client.delete_collection(_chroma_collection_name(kb_slug))
        except NotFoundError:
            pass
        # 旧实例的 collection 已删，不能再被检索到；有人租用时等归还再关
        if cached is not None:
            cached.retired = True
            if cached.in_use == 0:
                _close_stores([cached.store])
        elif own:
            _close_stores([client])


def delete_doc_vectors(kb_slug: str, source: str) -> bool:
    """删除某文档在 Chroma 中的全部向量（按 source=文件名 过滤）。

    刻意使用**原生 chromadb 客户端**而非 langchain Chroma：
    - 删除只依赖 metadata 过滤，不需要 embedding 计算；
    - embedding 配置（api_key 等）未就绪时，langchain 的 Chroma() 构造即抛
      'Missing credentials'，导致文档已删但向量残留（检索仍能搜到已删内容）。
    """
    from chromadb.errors import NotFoundError
    from . import keyword_index

    coll_name = _chroma_collection_name(kb_slug)
    # 整体兜底：任何阶段失败（含 chroma_client() 构造期，如目录损坏）
    # 都不放过关键词清理——否则已删文档在关键词路"复活"
    vectors_removed = True
    try:
        with folder_vectors.source_write(kb_slug), closing_chroma(chroma_client(kb_slug)) as client:
            try:
                col = client.get_collection(coll_name)
            except NotFoundError:
                pass
            else:
                col.delete(where={"source": source})
    except Exception:
        vectors_removed = False
        logging.getLogger(__name__).exception(
            "Chroma 向量删除失败（继续清理关键词索引）kb=%s source=%s", kb_slug, source)
    # 两路清理互相独立：任一路失败不拖累另一路（否则残留孤儿行）
    keywords_removed = keyword_index.delete_doc(kb_slug, source)
    return vectors_removed and keywords_removed is not False


def _fuse_key(text: str) -> str:
    """RRF 融合的 chunk 身份键：全文 md5（向量路与关键词路同源同文；
    不能用前缀——表格类 chunk 常共享相同开头，会把不同块错误合并）。"""
    import hashlib
    return hashlib.md5((text or "").strip().encode("utf-8")).hexdigest()


# RRF（倒数排名融合）常数：score = Σ 1/(K + rank)，与两路分数的量纲无关
RRF_K = 60


def _result_key(row: dict) -> str:
    """保留库、文档和块身份，不能把不同文档的相同文字合并成一份证据。"""
    return "\0".join((row.get("kb_slug", ""), row.get("source", ""),
                       row.get("chunk_id") or _fuse_key(row.get("text", "")),
                       row.get("image", "")))


def _merge_graph(fused: dict, scope_slugs: list[str], document_slugs: list[str],
                 query: str, limit: int) -> None:
    """图谱作为可降级的第三路召回，共享 RRF；只返回真实原文块。"""
    try:
        from .knowledge_graph import retrieve_passages
        with stage("graph"):
            rows = retrieve_passages(scope_slugs, document_slugs, query, limit=limit)
        for rank, row in enumerate(rows, 1):
            item = fused.setdefault(_result_key(row), {**row, "score": 0.0, "via": set()})
            via = item["via"]
            via = set(via.split("+")) if isinstance(via, str) else via
            if "graph" not in via:
                item["score"] += 1.0 / (RRF_K + rank)
            item["via"] = via | {"graph"}
            item["graph_paths"] = list(dict.fromkeys(item.get("graph_paths", []) + row["graph_paths"]))
    except Exception:
        report_gap("图谱", *document_slugs)
        logging.getLogger(__name__).warning("图谱召回失败（继续常规检索）", exc_info=True)


def _feed_current_sources(kb_slug):
    """自动数据子库只检索当前已发布指针，排除暂存、历史和已删除版本。"""
    if not kb_slug.startswith('syncitem-'):return None
    from .models import FeedRecord,Document
    record=FeedRecord.objects.select_related('document','feed').filter(kb__slug=kb_slug).first()
    if record and record.feed.adapter_spec.get('ingest_mode') == 'documents':
        # Document-mode feed children may also contain ordinary uploads.
        return None
    if not record or record.deleted or not record.document_id or record.document.status!=Document.Status.COMPLETED:return {}
    return {record.document.original_name:str(record.document_id)}


def _feed_document_search_scope(kb_slug: str) -> tuple[set[str], set[str]] | None:
    """Return searchable manual sources and generated sources for a feed child.

    The current FeedRecord pointer identifies the source document even for old
    names. The generated filename pattern also covers superseded versions.
    """
    from .models import Document, FeedRecord
    from .feeds import _is_managed_feed_document

    record = (FeedRecord.objects.select_related('feed').filter(kb__slug=kb_slug,
              feed__adapter_spec__ingest_mode='documents').first())
    if record is None:
        return None
    generated_ids = {pk for pk in (record.document_id, record.pending_document_id) if pk}
    manual_sources: set[str] = set()
    generated_sources: set[str] = set()
    for doc in Document.objects.filter(kb_id=record.kb_id).only('id', 'original_name', 'status'):
        if doc.pk in generated_ids or _is_managed_feed_document(doc):
            generated_sources.add(doc.original_name)
        elif doc.status == Document.Status.COMPLETED:
            manual_sources.add(doc.original_name)
    return manual_sources, generated_sources


def _without_generated_feed_documents(slugs: list[str]) -> list[str]:
    """Skip only child libraries that have no searchable manual upload."""
    if not slugs:
        return []
    from .models import Document, FeedRecord
    from .feeds import _is_managed_feed_document

    records = list(FeedRecord.objects.filter(
        kb__slug__in=slugs, feed__adapter_spec__ingest_mode='documents',
    ).values('kb_id', 'kb__slug', 'document_id', 'pending_document_id'))
    if not records:
        return slugs
    generated = {row['kb__slug']: row for row in records}
    manual: set[str] = set()
    for doc in Document.objects.filter(
            kb_id__in=[row['kb_id'] for row in records],
            status=Document.Status.COMPLETED).select_related('kb').only(
                'id', 'kb_id', 'kb__slug', 'original_name', 'status'):
        row = generated[doc.kb.slug]
        if doc.pk not in (row['document_id'], row['pending_document_id']) \
                and not _is_managed_feed_document(doc):
            manual.add(doc.kb.slug)
    return [slug for slug in slugs if slug not in generated or slug in manual]


class _FolderSources:
    """Source names, publication pointers, and graph-bearing children in this search scope."""
    def __init__(self, slugs, *, include_graph=True):
        from .models import Document, FeedRecord, GraphEntity, KnowledgeAssertion
        from .feeds import _is_managed_feed_document

        self.ids = {slug: {} for slug in slugs}
        self.completed = {slug: {} for slug in slugs}
        self.parents = {}
        self.published = {slug: {} for slug in slugs if slug.startswith("syncitem-")}
        self.manual = {}
        pointers = {}
        for slug, mode, current, pending, deleted in FeedRecord.objects.filter(kb__slug__in=slugs).values_list(
                "kb__slug", "feed__adapter_spec__ingest_mode", "document_id", "pending_document_id", "deleted"):
            if mode == "documents":
                self.manual[slug] = set()
                self.published.pop(slug, None)
            pointers[slug] = (current, pending, deleted)
        from .spreadsheet_rows import row_documents_q
        from django.db.models import BooleanField, Case, Value, When
        docs = Document.objects.filter(kb__slug__in=slugs).select_related("kb").annotate(
            row_only=Case(When(row_documents_q(), then=True), default=Value(False), output_field=BooleanField())).only(
            "pk", "kb_id", "kb__slug", "kb__parent_id", "original_name", "status", "spreadsheet_revision")
        restricted_sheets = set()
        suspended_names = {}
        for doc in docs.iterator(chunk_size=500):
            slug, name = doc.kb.slug, doc.original_name
            if doc.status == Document.Status.DISABLED:
                suspended_names.setdefault(slug, set()).add(name)
            if doc.status == Document.Status.DISABLED or doc.row_only or doc.spreadsheet_revision and doc.status != Document.Status.COMPLETED:
                restricted_sheets.add(slug)
                continue
            self.ids[slug][name] = str(doc.pk)
            self.parents[slug] = (doc.kb.parent_id, doc.kb_id)
            if doc.status == Document.Status.COMPLETED:
                self.completed[slug][name] = str(doc.pk)
            if doc.status != Document.Status.COMPLETED or slug not in pointers:
                continue
            current, pending, deleted = pointers[slug]
            if slug in self.manual and doc.pk not in (current, pending) and not _is_managed_feed_document(doc):
                self.manual[slug].add(name)
            elif slug in self.published and doc.pk == current and not deleted:
                self.published[slug][name] = str(doc.pk)
        for slug in restricted_sheets:
            self.manual[slug] = set(self.allowed_names(slug)) - suspended_names.get(slug, set())
        self.graphs = set()
        if include_graph:
            self.graphs = set(GraphEntity.objects.filter(kb__slug__in=slugs).order_by()
                              .values_list("kb__slug", flat=True).distinct())
            self.graphs.update(KnowledgeAssertion.objects.filter(document__kb__slug__in=slugs, status="verified")
                               .order_by().values_list("document__kb__slug", flat=True).distinct())

    def allowed_names(self, slug):
        names = self.completed[slug].keys()
        if slug in self.manual:
            names = names & self.manual[slug]
        if slug in self.published:
            names = names & self.published[slug].keys()
        return names

    def shared_vectors(self, slugs, embedding, limit):
        groups = {}
        for slug in slugs:
            parent, kb_id = self.parents.get(slug, (None, None))
            names = set(self.allowed_names(slug))
            if parent and names:
                groups.setdefault(parent, {})[slug] = (kb_id, names)
        hits = {}
        for parent, sources in groups.items():
            if len(sources) > 1:
                hits.update(folder_vectors.query(parent, sources, embedding, limit))
        return hits

    def searchable(self, slug):
        return bool(self.manual.get(slug, True) and self.published.get(slug, True))

    def still_published(self, results, managed):
        # A sync may replace or delete a source while vector search or reranking is underway.
        scoped = managed & {r.get("kb_slug") for r in results}
        if not scoped:
            return results
        current = _FolderSources(scoped, include_graph=False)
        return [r for r in results if r.get("kb_slug") not in scoped or
                (current.published.get(r["kb_slug"]) == self.published.get(r["kb_slug"])
                 and r.get("source") in current.manual.get(r["kb_slug"], current.published.get(r["kb_slug"], {}))
                 and current.ids[r["kb_slug"]].get(r["source"]) == r.get("doc_id"))]


def _warm_first(slugs):
    # Consume current leases before a cold open can evict the next library in the scan.
    with _VS_LOCK:
        warm = set(_VS_CACHE)
    return sorted(slugs, key=lambda slug: slug not in warm)


def search(kb_slug: str, query: str, k: int | None = None,
           query_embedding: list[float] | None = None,
           rerank_enabled: bool = True, *, skip_vector=False, folder=None, vector_rows=None) -> list[dict[str, Any]]:
    """混合检索：向量（语义）+ 关键词（精确编号/术语）双路召回，RRF 融合。

    - 向量路：Chroma 相似度（当前配置的 embedding 模型）
    - 关键词路：keyword.db 文本匹配（与 embedding 模型无关，换模型不影响）
    - 任一路失败自动降级为单路，不互相拖累
    - query_embedding：调用方（search_folder/eval）已嵌好的查询向量，传入则
      本库不再重复嵌入——跨库扇出时 N 次相同查询的远程嵌入变 1 次
    - rerank_enabled=False：跳过精排（search_folder 合并后做一次全局 rerank，
      替代此前每库各一次）
    """
    if folder is None:
        from .models import Document
        from .spreadsheet_rows import row_documents_q
        from django.db.models import Q
        restricted = Q(status=Document.Status.DISABLED) | row_documents_q() | Q(spreadsheet_revision__gt=0) & ~Q(status=Document.Status.COMPLETED)
        if Document.objects.filter(restricted, kb__slug=kb_slug).exists():
            folder = _FolderSources([kb_slug])
    if folder is None:
        feed_scope = _feed_document_search_scope(kb_slug)
        manual_sources = feed_scope[0] if feed_scope is not None else None
        published = _feed_current_sources(kb_slug)
    else:
        manual_sources = folder.manual.get(kb_slug)
        published = folder.published.get(kb_slug)
    if manual_sources == set() or published == {}:
        return []
    k = k or retrieval_settings()["top_k"]
    recall = max(k * 3, 15)

    # ---- 向量路 ----
    vec_docs = vector_rows if vector_rows is not None else []
    if vector_rows is None and not skip_vector:
        try:
            with contextlib.ExitStack() as stack:
                with stage("vector"):
                    vs = stack.enter_context(kb_vectorstore(kb_slug))
                if query_embedding is None:
                    with stage("embedding"):
                        query_embedding = vs.embeddings.embed_query(query)
                if query_embedding is None:
                    report_gap("语义", kb_slug)
                else:
                    with stage("vector"):
                        res = vs._collection.query(
                            query_embeddings=[query_embedding], n_results=recall,
                            **({'where': {'source': next(iter(published))}} if published is not None
                               else {'where': {'source': {'$in': sorted(manual_sources)}}}
                               if manual_sources is not None else {}),
                            include=["documents", "metadatas"])
                        for rank, (text, meta, cid) in enumerate(zip(
                                res["documents"][0], res["metadatas"][0], res["ids"][0]), 1):
                            vec_docs.append((rank, text, {**(meta or {}), "chunk_id": cid}))
        except Exception as e:
            report_gap("语义", kb_slug)
            # 降级为纯关键词检索，但必须留痕——embedding 端点挂掉时运维要能发现
            logging.getLogger(__name__).warning("向量检索失败（降级纯关键词）kb=%s: %s", kb_slug, e)
            vec_docs = []

    # ---- 关键词路 ----
    from . import keyword_index
    with stage("keyword"):
        kw_rows = keyword_index.search(
            kb_slug, query, limit=recall,
            **({'source': next(iter(published))} if published is not None else
               {'sources': sorted(manual_sources)} if manual_sources is not None else {}))

    # ---- RRF 融合（同一路内重复文本只计首次——语料里存在内容相同的 chunk） ----
    fused: dict[str, dict[str, Any]] = {}
    seen_vec: set[str] = set()
    for rank, text, meta in vec_docs:
        if published is not None and meta.get('source') not in published:continue
        if manual_sources is not None and meta.get('source') not in manual_sources:continue
        # 图片块以「图+上下文」独立身份参与融合（同名图的上下文与文本块不同，
        # 但 page_content 可能与章节文本块相同 → 融合键必须带上图片名防撞）
        key = _result_key({**meta, "text": text, "kb_slug": kb_slug})
        if key in seen_vec:
            continue
        seen_vec.add(key)
        item = fused.setdefault(key, {
            "text": text, "source": meta.get("source", ""),
            "section": meta.get("section") or meta.get("drug_name") or "",
            "score": 0.0, "via": set(),
            "chunk_id": meta.get("chunk_id", ""),
            "kb_slug": kb_slug,
        })
        if meta.get("type") == "image":
            item["type"] = "image"
            item["image"] = meta.get("image", "")
        item["score"] += 1.0 / (RRF_K + rank)
        item["via"].add("vec")
    seen_kw: set[str] = set()
    for rank, row in enumerate(kw_rows, start=1):
        if published is not None and row.get('source') not in published:continue
        if manual_sources is not None and row.get('source') not in manual_sources:continue
        key = _result_key({**row, "kb_slug": kb_slug})
        if key in seen_kw:
            continue
        seen_kw.add(key)
        item = fused.setdefault(key, {
            "text": row["text"], "source": row["source"], "section": row["section"],
            "score": 0.0, "via": set(), "chunk_id": row.get("chunk_id", ""),
            "kb_slug": kb_slug,
        })
        item["score"] += 1.0 / (RRF_K + rank)
        item["via"].add("kw")

    if folder is None or kb_slug in folder.graphs:
        _merge_graph(fused, [kb_slug], [kb_slug], query, recall)
    if manual_sources is not None:
        fused = {key: row for key, row in fused.items()
                 if row.get('source') in manual_sources}
    results = sorted(fused.values(), key=lambda r: r["score"], reverse=True)[:k]

    # ---- 重排序（可选）：RRF 融合序取前若干 → cross-encoder 精排 → 取 top_k。
    # 失败/未启用自动降级用融合序，不阻断。----
    from . import rerank as rerank_mod
    if rerank_enabled and rerank_mod.rerank_settings()["enabled"] and len(results) > 1:
        candidates = sorted(fused.values(), key=lambda r: r["score"], reverse=True)[:max(k * 2, 8)]
        with stage("rerank"):
            rr = rerank_mod.rerank(query, [c["text"] for c in candidates], top_n=k)
        if rr:
            reranked = []
            for it in rr:
                idx = it.get("index")
                if idx is not None and 0 <= idx < len(candidates):
                    item = dict(candidates[idx])
                    via = item["via"]
                    via = "+".join(sorted(via)) if isinstance(via, set) else str(via)
                    item["via"] = via + "+rr"
                    item["rerank_score"] = round(it.get("relevance_score", 0.0), 4)
                    reranked.append(item)
            if reranked:
                results = reranked[:k]

    # set 不能 JSON 序列化 → 转字符串（vec / kw / vec+kw）
    for r in results:
        if isinstance(r.get("via"), set):
            r["via"] = "+".join(sorted(r["via"]))

    # 文件名 → doc_id 映射（来源出处链接需要 doc_id 指向查看页）。
    if folder is not None:
        name_to_id = folder.ids[kb_slug]
    else:
        name_to_id = {}
        try:
            from .models import Document
            for name, pk in Document.objects.filter(kb__slug=kb_slug).values_list("original_name", "pk"):
                name_to_id[name] = str(pk)
        except Exception:
            pass

    for r in results:
        r["doc_id"] = (published.get(r['source'],'') if published is not None else r.get("doc_id") or name_to_id.get(r["source"], ""))
    if folder is None and published is not None and _feed_current_sources(kb_slug)!=published:return []
    return results


def is_kb_ready(kb_slug: str) -> bool:
    """该 KB 是否已有向量。"""
    try:
        with kb_vectorstore(kb_slug) as vs:
            return vs._collection.count() > 0  # noqa: SLF001
    except Exception:
        return False


IMAGE_RESULT_LIMIT = 8
IMAGE_MAX_DISTANCE = 1.45


def _image_distance(value, max_distance: float = IMAGE_MAX_DISTANCE) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        distance = float(value)
    except (TypeError, ValueError):
        return None
    return distance if math.isfinite(distance) and 0 <= distance <= max_distance else None


def _image_lane(slugs: list[str], query_embedding: list[float] | None,
                limit: int = IMAGE_RESULT_LIMIT, max_distance: float = IMAGE_MAX_DISTANCE, *, folder=None) -> list[dict[str, Any]]:
    """图片块专用召回道（WeMM 多模态块，type=image）。

    实测多模态块与文本查询存在固有模态鸿沟（同查询下文本块余弦≈0.5、
    图片块仅≈0.35），887 个文本块混排时 20 个图片块永远进不了 top-k 召回窗口，
    图纸类文档的图片因此「搜不到」。这里按 where=type=image 独立召回，
    跨库合并后按距离升序取前 limit 张，由调用方并入结果尾部——
    语义命中区的「可命中图片」承诺由此兑现。
    max_distance：相关性阈值（余弦距离）。相关图（带文本锚定）实测
    0.5~0.7、弱锚定 CAD 图纸 ≈1.35、无关图（如随手照片对扭矩查询）
    ≥1.6——1.45 在「滤掉真无关」与「保留弱相关图纸」之间取折中。
    任何失败降级为空列表，不影响文本检索。
    """
    if query_embedding is None:
        return []
    if folder is None:
        from .models import Document
        if Document.objects.filter(kb__slug__in=slugs, status=Document.Status.DISABLED).exists():
            folder = _FolderSources(slugs, include_graph=False)
        slugs = _without_generated_feed_documents(slugs)
    order = {slug: i for i, slug in enumerate(slugs)}
    ranked: list[tuple[float, dict[str, Any]]] = []
    for slug in _warm_first(slugs):
        if folder is not None:
            manual_sources = folder.manual.get(slug, folder.published.get(slug))
        else:
            feed_scope = _feed_document_search_scope(slug)
            manual_sources = feed_scope[0] if feed_scope is not None else None
        try:
            image_where: dict = {'type': 'image'}
            if manual_sources is not None:
                image_where = {'$and': [image_where,
                                       {'source': {'$in': sorted(manual_sources)}}]}
            with kb_vectorstore(slug) as vs:
                res = vs._collection.query(  # noqa: SLF001
                    query_embeddings=[query_embedding], n_results=limit,
                    where=image_where,
                    include=["documents", "metadatas", "distances"],
                )
            docs = (res.get("documents") or [[]])[0] or []
            metas = (res.get("metadatas") or [[]])[0] or []
            dists = (res.get("distances") or [[]])[0] or []
            cids = (res.get("ids") or [[]])[0] or []
            for d, m, dist, cid in zip(docs, metas, dists, cids):
                m = m or {}
                if manual_sources is not None and m.get('source') not in manual_sources:
                    continue
                distance = _image_distance(dist, max_distance)
                if not m.get("image") or distance is None:
                    continue
                item = {
                    "text": (d or "").strip() or "文档插图",
                    "source": m.get("source", ""),
                    "section": m.get("section", ""),
                    "score": 0.0, "via": "img",
                    "type": "image", "image": m["image"],
                    "chunk_id": cid or "",
                    "kb_slug": slug,
                    # 原始余弦距离（0=完全相同，2=相反）：供前端换算图文相似度
                    "distance": distance,
                }
                if isinstance(m.get("page"), int):
                    item["page_block"] = True  # 整页视觉块（视觉文档模式）
                    item["page_index"] = m["page"]
                ranked.append((distance, item))
        except Exception:
            report_gap("图片", slug)
            logging.getLogger(__name__).warning(
                "图片召回道失败（跳过该库）kb=%s", slug, exc_info=True)
    ranked.sort(key=lambda t: (t[0], order[t[1]["kb_slug"]]))
    out = []
    seen = set()
    for _distance, item in ranked:
        identity = (item['kb_slug'], item['source'], item['image'])
        if identity in seen:
            continue
        seen.add(identity)
        out.append(item)
        if len(out) >= limit:
            break
    # doc_id 映射（与 search() 同款：来源出处链接需要 doc_id）
    if out:
        try:
            from .models import Document
            name_to_id = {} if folder is not None else {
                (d["kb__slug"], d["original_name"]): str(d["id"])
                for d in Document.objects.filter(
                    kb__slug__in=slugs).exclude(status=Document.Status.DISABLED).values("kb__slug", "original_name", "id")
            }
            for r in out:
                r["doc_id"] = (folder.ids[r["kb_slug"]].get(r["source"], "") if folder is not None
                               else name_to_id.get((r["kb_slug"], r["source"]), ""))
                # 图片块 id 规则 img-<doc_id>-<hash>（入库时生成）；老向量库
                # 查询未带 id 的在这里按同一规则补
                if r.get("type") == "image" and not r.get("chunk_id"):
                    r["chunk_id"] = f"img-{r['doc_id']}-{r['image']}"
            out = [r for r in out if r["doc_id"]]
        except Exception:
            report_gap("图片", *slugs)
            logging.getLogger(__name__).warning("图片召回道 doc_id 映射失败", exc_info=True)
            return []
    return out


@config_read_scope()
def search_folder(child_slugs: list[str], query: str, k: int | None = None,
                  include_images: bool = False,
                  graph_scope_slugs: list[str] | None = None, *, selected_documents=None, include_graph=True,
                  rerank_enabled=True) -> list[dict[str, Any]]:
    """Embed once and search the authorized documents across child libraries.

    Ready siblings share a folder vector query. Children with missing or stale
    projections use their canonical index. Fuse vector, keyword and graph hits
    before reranking once. Optional image hits bypass the text reranker.
    """
    child_slugs = list(dict.fromkeys(child_slugs))
    from .models import Document
    scoped = (not include_graph or len(child_slugs) > 1 or selected_documents or
              Document.objects.filter(kb__slug__in=child_slugs, status=Document.Status.DISABLED).exists())
    folder = None
    if scoped:
        folder = _FolderSources(child_slugs) if include_graph else _FolderSources(child_slugs,include_graph=False)
    child_slugs = ([s for s in child_slugs if folder.searchable(s)] if folder is not None
                   else _without_generated_feed_documents(child_slugs))
    k = k or retrieval_settings()["top_k"]
    if not child_slugs:
        return []

    managed = set(folder.manual) | set(folder.published) if folder is not None else set()
    if selected_documents:
        for slug in child_slugs:
            folder.manual[slug] = set(folder.allowed_names(slug)) & selected_documents[slug].keys()
        child_slugs = [slug for slug in child_slugs if folder.searchable(slug)]
        if not child_slugs:
            return []
    if folder is not None:
        counts(documents=sum(len(folder.allowed_names(slug)) for slug in child_slugs))
    q_emb: list[float] | None = None
    try:
        with stage("embedding"):
            q_emb = _embeddings().embed_query(query)
    except Exception as e:
        logging.getLogger(__name__).warning(
            "跨库查询嵌入失败（各库降级纯关键词）: %s", str(e)[:120])
    if q_emb is None:
        report_gap("语义", *child_slugs)

    shared = {}
    if folder is not None and q_emb is not None and not selected_documents:
        with stage("vector"):
            shared = folder.shared_vectors(child_slugs, q_emb, max(k * 3, 15))
    counts(shared_libraries=len(shared))
    per_child = {}
    for slug in _warm_first(child_slugs):
        try:
            per_child[slug] = search(slug, query, k=k, query_embedding=q_emb, rerank_enabled=False,
                                     skip_vector=q_emb is None, folder=folder,
                                     **({"vector_rows": shared[slug]} if slug in shared else {}))
        except Exception:
            report_gap("子库", slug)
            logging.getLogger(__name__).exception("子库检索失败（跳过）kb=%s", slug)
    # Merge in the original scope order so cache state never breaks ranking ties.
    all_results = [row for slug in child_slugs for row in per_child.get(slug, ())]

    if include_images:
        # The image panel has a separate distance-scored lane. Generic vector
        # recall has no distances and must not bypass that lane's cutoff or cap.
        all_results = [r for r in all_results if r.get('type') != 'image']

    # 跨库去重：同一块只保留一次，RRF 分累加后统一排序
    fused: dict[str, dict[str, Any]] = {}
    for r in all_results:
        key = _result_key(r)
        if key in fused:
            fused[key]["score"] = (fused[key].get("score", 0) or 0) + (r.get("score", 0) or 0)
        else:
            fused[key] = r
    if include_graph:
        _merge_graph(fused, list(dict.fromkeys(child_slugs + (graph_scope_slugs or []))),
                     child_slugs, query, max(k * 3, 15))
    if folder is not None and folder.manual:
        fused = {key: r for key, r in fused.items() if r["kb_slug"] not in folder.manual
                 or r.get("source") in folder.manual[r["kb_slug"]]}
    if selected_documents:
        fused = {key: r for key, r in fused.items()
                 if r.get("doc_id") and selected_documents.get(r["kb_slug"], {}).get(r["source"]) == r["doc_id"]}
    results = sorted(fused.values(), key=lambda r: r["score"], reverse=True)[:k]

    # ---- 全局单次精排（失败/未启用降级融合序）----
    from . import rerank as rerank_mod
    rr_cfg = rerank_mod.rerank_settings()
    if rerank_enabled and rr_cfg["enabled"] and len(results) > 1:
        candidates = sorted(fused.values(), key=lambda r: r["score"], reverse=True)[:max(k * 2, 8)]
        with stage("rerank"):
            rr = rerank_mod.rerank(query, [c["text"] for c in candidates], top_n=k)
        if rr:
            reranked = []
            for it in rr:
                idx = it.get("index")
                if idx is not None and 0 <= idx < len(candidates):
                    item = dict(candidates[idx])
                    via = item.get("via")
                    via = "+".join(sorted(via)) if isinstance(via, set) else str(via)
                    item["via"] = via + "+rr"
                    item["rerank_score"] = round(it.get("relevance_score", 0.0), 4)
                    reranked.append(item)
            if reranked:
                results = reranked[:k]

    for r in results:
        if isinstance(r.get("via"), set):
            r["via"] = "+".join(sorted(r["via"]))

    # ---- 图片专用召回道（精排后并入：rerank 只看文本，图片必被弃）----
    if include_images:
        results.extend(_image_lane(child_slugs, q_emb, folder=folder) if folder is not None
                       else _image_lane(child_slugs, q_emb))
    if selected_documents:
        results = [r for r in results if selected_documents.get(r.get("kb_slug"), {}).get(r.get("source"))
                   == r.get("doc_id") and r.get("doc_id")]
    return folder.still_published(results, managed) if folder is not None else results


def fetch_doc(
    kb_slug: str,
    source: str = "",
    section: str = "",
    contains: str = "",
    limit: int = 40,
) -> list[dict[str, Any]]:
    """按元数据/内容条件提取一个文档库的片段（不做相似度检索）。

    用于「取完整表格/列表」这类需求：相似度检索只返回 top_k 片段，会漏掉同一张表
    被切到其它块里的行；这里按 source/section 元数据 + 内容关键词一次性取出全部命中片段，
    按入库顺序（即文档原序）返回，便于把碎片拼回完整内容。

    参数:
        source: 限定文档文件名（不传则该库下所有文档）。
        section: 限定章节名（切块时按 ## 标题提取；不传则所有章节）。
        contains: 只保留正文含该子串的片段（用于跨章节/section 元数据缺失的表格，
                  如 contains="受力部件" 可抓全一张散落多块的表）。
        limit: 最多返回片段数（控制 token 用量，默认 40）。

    返回: [{"text","source","section"}, ...]，按入库顺序。
    """
    from .models import Document, FeedRecord
    # Canonical chunks in older collections are identified by file name. In
    # case two revisions share a name, never attribute disabled chunks to a live file.
    suspended = set(Document.objects.filter(kb__slug=kb_slug, status=Document.Status.DISABLED)
                    .values_list("original_name", flat=True))
    if source in suspended:
        return []
    generated = (FeedRecord.objects.select_related('document')
                 .filter(kb__slug=kb_slug,
                         feed__adapter_spec__ingest_mode='documents').first())
    feed_scope = _feed_document_search_scope(kb_slug) if generated is not None else None
    manual_sources = feed_scope[0] if feed_scope is not None else None
    generated_sources = feed_scope[1] if feed_scope is not None else set()
    raw_out: list[dict[str, Any]] = []
    if generated is not None and (not source or source == getattr(generated.document, 'original_name', None)):
        # These source files are deliberately not embedded or keyword-indexed.
        # Read the current saved Markdown directly for an explicit document
        # request, using bounded in-memory chunks for normal evidence selection.
        doc = generated.document
        if (not generated.deleted and doc is not None and doc.status == Document.Status.COMPLETED
                and doc.original_name not in suspended):
            markdown = doc.md_content or ''
            headings = list(re.finditer(r'(?m)^#{1,6}\s+(.+?)\s*$', markdown))
            sections = ([('', markdown[:headings[0].start()])] if headings and headings[0].start() else [])
            sections.extend((match.group(1).strip(), markdown[match.start():
                             headings[index + 1].start() if index + 1 < len(headings) else len(markdown)])
                            for index, match in enumerate(headings))
            if not headings:
                sections = [('', markdown)]
            for name, content in sections:
                if section and section != name:
                    continue
                for start in range(0, len(content), 4000):
                    text = content[start:start + 4000]
                    if contains and contains not in text:
                        continue
                    raw_out.append({'text': text, 'source': doc.original_name,
                                    'section': name, 'chunk_id': '', 'doc_id': str(doc.pk)})
                    if len(raw_out) >= limit:
                        return raw_out
    if source and source in generated_sources:
        return raw_out
    if source and manual_sources is not None and source not in manual_sources:
        return []
    if manual_sources is not None and not manual_sources:
        return raw_out
    if len(raw_out) >= limit:
        return raw_out
    where: dict[str, str] = {}
    if source:
        where["source"] = source
    if section:
        where["section"] = section

    # 注意：limit 是对【最终输出】的上限，不能下推给 Chroma 的 limit。
    # 因为 contains 是取出后才做的过滤，若先 limit=N 再过滤，会把目标片段
    # 排在 N 之后的情况漏掉（整本文档可能几百块，关键词散落在各处）。
    # 所以先全量取（仅按 where 过滤），再用 contains 过滤，最后截断到 limit。
    with kb_vectorstore(kb_slug) as vs:
        res = vs._collection.get(  # noqa: SLF001  与 views.py 的 delete(where=) 同一模式
            where=where or None,
            include=["documents", "metadatas"],
        )
    out: list[dict[str, Any]] = []
    docs = res.get("documents") or []
    metas = res.get("metadatas") or []
    ids = list(res.get("ids") or []) + [""] * max(0, len(docs) - len(res.get("ids") or []))
    for doc, meta, cid in zip(docs, metas, ids):
        text = doc or ""
        if contains and contains not in text:
            continue
        m = meta or {}
        if m.get("source") in suspended or manual_sources is not None and m.get('source') not in manual_sources:
            continue
        out.append({
            "text": text,
            "source": m.get("source", ""),
            # 优先 section，回退旧向量的 drug_name
            "section": m.get("section") or m.get("drug_name") or "",
            "chunk_id": cid or "",
        })
    return (raw_out + out)[:limit]
