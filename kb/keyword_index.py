"""关键词检索索引（混合检索的 BM25 一路）。

设计（见 docs/rag-improvements-roadmap.md P0）：
- 与 Chroma 平行存同一批 chunk 的清洗文本（run_indexing 时双写）；
- 检索为纯文本匹配：CJK 二元组（bigram）+ 字母数字词，词频 × IDF 打分；
- 不用 FTS5：其分词器对中文（unicode61 连续 CJK 成单 token）和短词（trigram
  要求 ≥3 字符）都有坑，而本项目规模（每库 ≤ 数千 chunk）LIKE 预过滤 + Python
  打分是毫秒级，且对任意语言/长度确定性成立；
- 与 embedding 模型完全无关（换 WeMM/Qwen3 不影响本路）；
- 全部操作 try/except 包裹：关键词路任何故障只降级为纯向量，不阻断检索。

图片等多模态块无文本则不入库，仅走向量路；后续可用 MinerU 图片说明文字
作为文本代理入库（见 roadmap）。
"""
from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
import threading
from collections import OrderedDict
from pathlib import Path

from django.conf import settings

from .search_coverage import report_gap

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_CHUNKS = OrderedDict()  # (library, document) -> its chunks, while the index is not written
_CHUNKS_CHARS = [0]
_CHUNKS_LIMIT = 16_000_000  # characters held together
_CHUNKS_MAX_DOCUMENTS = 1024
_STAMP = [None]
_WRITES = [0]

# CJK 字符区段（用于词项切分）
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
# 字母数字词，允许中间的 - _ . 连接（图纸号 61250-56-0011、型号 M30x2 等保持整体）
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*|[\u4e00-\u9fff\u3400-\u4dbf]+")


def _db_path() -> Path:
    # DATA_DIR（部署时 = /data/data，随 /data 卷持久化；旧写法 BASE_DIR/data
    # 在容器里落在镜像内，重部署即丢，且与备份包 data/keyword.db 布局不符）
    d = Path(settings.DATA_DIR)
    d.mkdir(parents=True, exist_ok=True)
    return d / "keyword.db"


_SCHEMA_READY = None


def _conn() -> sqlite3.Connection:
    global _SCHEMA_READY
    path = _db_path()
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA journal_mode=WAL")
    stat = path.stat()
    database = (path, stat.st_dev, stat.st_ino)
    if _SCHEMA_READY != database:
        # Serialize upgrades across the web and ingestion processes.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS chunk ("
            " kb_slug TEXT NOT NULL, source TEXT NOT NULL DEFAULT '',"
            " section TEXT NOT NULL DEFAULT '', text TEXT NOT NULL,"
            " chunk_id TEXT NOT NULL DEFAULT '')"
        )
        # 旧库升级：chunk_id 列后加（溯源引入前的库没有）
        cols = [r[1] for r in conn.execute("PRAGMA table_info(chunk)").fetchall()]
        if "chunk_id" not in cols:
            conn.execute("ALTER TABLE chunk ADD COLUMN chunk_id TEXT NOT NULL DEFAULT ''")
        if "doc_id" not in cols:
            conn.execute("ALTER TABLE chunk ADD COLUMN doc_id TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunk_kb ON chunk(kb_slug)"
        )
        conn.commit()
        _SCHEMA_READY = database
    return conn


# ------------------------------------------------------------------
# 索引有没有被写过（读出的切片能不能留给下一次）
# ------------------------------------------------------------------
@contextlib.contextmanager
def _writing():
    """The index is about to change: what was read before is not what is there after."""
    _WRITES[0] += 1
    yield


def _seen():
    """What changes whenever the index is written, by this process or by another one through its files.

    An empty write-ahead file holds nothing, so the time it was created is not part of it.
    """
    path = _db_path()
    try:
        main = path.stat()
    except OSError:
        return None
    try:
        side = path.with_name(path.name + '-wal').stat()
    except OSError:
        side = None
    wal = (side.st_ino, side.st_size, side.st_mtime_ns) if side and side.st_size else None
    return (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, wal, _WRITES[0])


def _unchanged():
    """Forget every chunk read before once the index looks written; tell whether what was read can stand.

    Callers hold the lock. Without a file there is nothing to remember from either.
    """
    seen = _seen()
    if seen != _STAMP[0]:
        _STAMP[0] = seen
        _CHUNKS.clear()
        _CHUNKS_CHARS[0] = 0
    return seen is not None


# ------------------------------------------------------------------
# 写入 / 删除（与向量库生命周期同步）
# ------------------------------------------------------------------
def add_chunks(kb_slug: str, chunks: list, ids: list[str] | None = None, *, strict=False, shared_name=False, document_id=None) -> None:
    """向量化成功后同步写入关键词索引。chunks 为 LCDocument 列表，
    ids 为对应的向量 id（与 Chroma 同源，溯源/证据面板按 id 关联；可缺省）。

    同 (kb_slug, source) 的旧行先删（同文档重建场景），保证幂等。
    """
    if not chunks:
        return
    rows = []
    for i, c in enumerate(chunks):
        meta = getattr(c, "metadata", None) or {}
        text = (getattr(c, "page_content", "") or "").strip()
        if not text:
            continue
        cid = (ids[i] if ids and i < len(ids) else "") or ""
        rows.append((kb_slug, meta.get("source", ""), meta.get("section", ""), text, cid,
                     str(document_id or meta.get("doc_id") or "")))
    if not rows:
        return
    try:
        with _LOCK, _writing(), contextlib.closing(_conn()) as conn, conn:
            if shared_name:
                if document_id:
                    conn.execute("DELETE FROM chunk WHERE kb_slug = ? AND source = ? AND doc_id = ?",
                                 (kb_slug, rows[0][1], str(document_id)))
                conn.executemany("DELETE FROM chunk WHERE kb_slug = ? AND chunk_id = ?", ((kb_slug, cid) for cid in ids))
            else:
                conn.execute("DELETE FROM chunk WHERE kb_slug = ? AND source = ?", (kb_slug, rows[0][1]))
            conn.executemany(
                "INSERT INTO chunk (kb_slug, source, section, text, chunk_id, doc_id) VALUES (?,?,?,?,?,?)",
                rows,
            )
    except Exception:
        logger.exception("关键词索引写入失败（kb=%s）", kb_slug)
        if strict:
            raise


def _readable_source(kb_slug, source):
    from .deletion_visibility import source_owners
    return source_owners([kb_slug], [source]).get((kb_slug, source))


def adjacent_chunks(kb_slug, source, chunk_id, direction, *, anchor_text="", document_id=None):
    """Keep the anchor and its immediate neighbours within the same document."""
    if direction not in ("prev", "next", "both"):
        raise ValueError("相邻方向无效。")
    scope = "kb_slug=? AND source=?"
    args = (kb_slug, source)
    if document_id:
        scope += " AND doc_id IN ('', ?)"
        args += (str(document_id),)
    with _LOCK, contextlib.closing(_conn()) as conn:
        select = f"SELECT rowid, chunk_id, doc_id FROM chunk WHERE {scope}"
        matches = conn.execute(select + " AND chunk_id=? LIMIT 2", (*args, chunk_id)).fetchall() if chunk_id else []
        if not matches and anchor_text:
            matches = conn.execute(select + " AND substr(text,1,2400)=? LIMIT 2", (*args, anchor_text[:2400])).fetchall()
        if len(matches) != 1:
            return []
        anchor, cid, pk = matches[0]
        rows = []
        for side, comparison, order in (("prev", "<", "DESC"), ("next", ">", "ASC")):
            if direction in (side, "both"):
                row = conn.execute(f"SELECT chunk_id, section, text, doc_id FROM chunk WHERE {scope} "
                                   f"AND rowid{comparison}? ORDER BY rowid {order} LIMIT 1", (*args, anchor)).fetchone()
                if row:
                    rows.append(row)
    owners = _readable_source(kb_slug, source)
    owner = owners.resolve({"doc_id": pk, "chunk_id": cid}) if owners else None
    if not owner or document_id and owner != str(document_id):
        return []
    return [{"chunk_id": c, "section": s, "text": t} for c, s, t, d in rows
            if owners.resolve({"doc_id": d, "chunk_id": c}) == owner]


def get_chunks(kb_slug: str, source: str, *, document_id=None) -> list[dict]:
    """取某文档在某库下的全部切片，按入库顺序（≈文档顺序）返回。

    供引用切片查看页（document_slices）列出命中切片用。失败返回 []。

    核对来源时同一篇文档的切片被反复读取：索引没有被写入（本进程的写入，或别的进程改了索引文件），
    读过一次的切片就留给下一次，不再为同一篇文档把整库的切片再扫一遍。返回的是副本。
    """
    try:
        with _LOCK:
            key = (kb_slug, source)
            if _unchanged() and key in _CHUNKS:
                _CHUNKS.move_to_end(key)
                rows = _CHUNKS[key][1]
            else:
                seen = _STAMP[0]
                with contextlib.closing(_conn()) as conn:
                    rows = conn.execute(
                        "SELECT text, section, chunk_id, doc_id FROM chunk WHERE kb_slug = ? AND source = ? ORDER BY rowid",
                        key,
                    ).fetchall()
                size = sum(len(t) + len(s or "") + len(c or "") + len(d) for t, s, c, d in rows)
                if size <= _CHUNKS_LIMIT and seen is not None and _seen() == seen:
                    _CHUNKS[key] = (size, rows)
                    _CHUNKS_CHARS[0] += size
                    while len(_CHUNKS) > _CHUNKS_MAX_DOCUMENTS or _CHUNKS_CHARS[0] > _CHUNKS_LIMIT:
                        _CHUNKS_CHARS[0] -= _CHUNKS.popitem(last=False)[1][0]
        # Also check cache hits. Failed physical cleanup may not have touched the index yet.
        owners = _readable_source(kb_slug, source) if rows else None
        if not owners or (document_id is None and len(owners.ids) != 1):
            return []
        expected = str(document_id) if document_id is not None else next(iter(owners.ids))
        return [{"text": t, "section": s or "", "chunk_id": c or ""} for t, s, c, d in rows
                if owners.resolve({"doc_id": d, "chunk_id": c}) == expected]
    except Exception:
        report_gap("原文", kb_slug)
        logger.exception("关键词索引读取失败（kb=%s source=%s）", kb_slug, source)
        return []


def delete_ids(kb_slug, ids):
    with _LOCK, _writing(), contextlib.closing(_conn()) as conn, conn:
        conn.executemany("DELETE FROM chunk WHERE kb_slug = ? AND chunk_id = ?", ((kb_slug, cid) for cid in ids))


def source_owners(kb_slug, source):
    """Read current keyword identities even while deletion hides the document."""
    with _LOCK, contextlib.closing(_conn()) as conn:
        return {cid: owner or None for cid, owner in conn.execute(
            "SELECT chunk_id, doc_id FROM chunk WHERE kb_slug = ? AND source = ?", (kb_slug, source))}


def source_ids(kb_slug, source):
    """Strict identity read for deletion; an unavailable index must leave the job pending."""
    with _LOCK, contextlib.closing(_conn()) as conn:
        return {row[0] for row in conn.execute(
            "SELECT chunk_id FROM chunk WHERE kb_slug = ? AND source = ?", (kb_slug, source))}


def delete_doc(kb_slug: str, source: str) -> bool:
    """删除文档时同步清理（与 retriever.delete_doc_vectors 配对）。"""
    try:
        with _LOCK, _writing(), contextlib.closing(_conn()) as conn, conn:
            conn.execute(
                "DELETE FROM chunk WHERE kb_slug = ? AND source = ?", (kb_slug, source))
        return True
    except Exception:
        logger.exception("关键词索引删除失败（kb=%s source=%s）", kb_slug, source)
        return False


def delete_kb(kb_slug: str) -> bool:
    """整库重建前清空（与 reindex_clean 的集合重建配对）。"""
    try:
        with _LOCK, _writing(), contextlib.closing(_conn()) as conn, conn:
            conn.execute("DELETE FROM chunk WHERE kb_slug = ?", (kb_slug,))
        return True
    except Exception:
        logger.exception("关键词索引清库失败（kb=%s）", kb_slug)
        return False


# ------------------------------------------------------------------
# 检索
# ------------------------------------------------------------------
def query_terms(query: str) -> list[str]:
    """切词：字母数字词原样保留；CJK 连续串切成二元组（中文标准做法，
    完整短语会命中全部 bigram，散词只命中部分，天然带区分度）。"""
    out: list[str] = []
    for tok in _TOKEN_RE.findall(query or ""):
        if _CJK_RE.match(tok[0]):  # CJK 串 → bigram
            if len(tok) == 1:
                out.append(tok)
            else:
                out.extend(tok[i:i + 2] for i in range(len(tok) - 1))
        else:
            out.append(tok)  # 编号 / 材质牌号 / 英文词
    # 去重保序
    seen, deduped = set(), []
    for t in out:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    return deduped[:16]  # 防超长 query 拖慢打分


def search(kb_slug: str, query: str, limit: int = 20, *, source: str | None = None,
           sources: list[str] | None = None, owners=None) -> list[dict]:
    """关键词检索：LIKE 预过滤 + 词频 × IDF 打分。

    source 或 sources 非空时先限定文档再排序，避免其它文档挤占候选名额。
    返回 [{"text","source","section","score"}]（按分数降序，≤ limit）。
    任何异常返回 []（降级纯向量）。
    """
    terms = query_terms(query)
    if not terms:
        return []
    if sources is not None and not sources:
        return []
    try:
        # 锁内只做 fetch（连接即开即关）；打分在锁外，不阻塞其它库的读写
        with _LOCK, contextlib.closing(_conn()) as conn:
            scope_sql = "kb_slug = ?"
            scope_params = [kb_slug]
            if source is not None:
                scope_sql += " AND source = ?"
                scope_params.append(source)
            elif sources is not None:
                scope_sql += " AND source IN (" + ",".join("?" for _ in sources) + ")"
                scope_params.extend(sources)
            total = conn.execute(
                f"SELECT COUNT(*) FROM chunk WHERE {scope_sql}", scope_params).fetchone()[0]
            if not total:
                return []
            like_sql = " OR ".join(["text LIKE ? ESCAPE '\\'"] * len(terms))
            esc = [f"%{t.replace(chr(92), chr(92)*2).replace('%', chr(92)+'%').replace('_', chr(92)+'_')}%" for t in terms]
            rows = conn.execute(
                f"SELECT text, source, section, chunk_id, doc_id FROM chunk WHERE {scope_sql} AND ({like_sql})",
                [*scope_params, *esc],
            ).fetchall()
        if not rows:
            return []
        import math

        # 词频统计（IDF 用）：一次遍历同时累计所有词项的文档频率
        low_texts = [r[0].lower() for r in rows]
        n_t: dict[str, int] = {t: 0 for t in terms}
        for t in terms:
            tl = t.lower()
            n_t[t] = sum(1 for lt in low_texts if tl in lt)
        idf = {t: math.log(1 + total / (1 + n_t[t])) for t in terms}

        scored = []
        for (text, source, section, chunk_id, owner_id), low in zip(rows, low_texts):
            sc = 0.0
            for t in terms:
                c = low.count(t.lower())
                if c:
                    sc += c * idf[t]
            if sc > 0:
                scored.append({"text": text, "source": source,
                               "section": section, "score": sc,
                               "chunk_id": chunk_id or "", "doc_id": owner_id})
        # Folder retrieval already resolved its whole scope in one query and
        # validates it again after reranking. Direct callers need the same guard.
        from .deletion_visibility import row_owner, source_owners
        if owners is None:
            owners = {name: entry for (_, name), entry in source_owners(
                [kb_slug], {r["source"] for r in scored}).items()}
        scored = [dict(row, doc_id=pk) for row in scored if (pk := row_owner(owners, row))]
        scored.sort(key=lambda r: r["score"], reverse=True)
        return scored[:limit]
    except Exception:
        report_gap("关键词", kb_slug)
        logger.exception("关键词检索失败（kb=%s）", kb_slug)
        return []
