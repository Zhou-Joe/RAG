"""Owner-scoped hybrid retrieval over the current revisions of agent.md."""
from __future__ import annotations

import math
import re
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from uuid import UUID

import httpx
import numpy as np
from django.core.cache import cache
from django.db import OperationalError
from openai import OpenAIError

from . import config, personal_services
from .db_retry import is_lock_error
from .keyword_index import query_terms
from .models import PersonalMemoryEntry as Entry
from .personal_memory import _address_entries, _alias, _normal, current_revisions, entry_snapshot

_STOP = set("什么 我们 一个 怎么 哪里 在哪 这个 那个 的是 里的 了吗 可以 应该 是谁 要收 the what for and how is my our where do we who".split())
_ASCII_WORD = re.compile(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*")
_TIMEOUT = 4
_MIN_COSINE = 0.45


@dataclass
class SearchResult:
    notes: list[dict]
    revisions: set[UUID]
    mode: str


def _lexical(entries, query):
    terms = [t for t in query_terms(query) if t not in _STOP]
    ids = {t for t in _ASCII_WORD.findall(query) if any(c.isdigit() for c in t) and len(t) > 1}
    ranked, exact = {}, set()
    for entry in entries:
        text = _normal(entry.text)
        words = set(_ASCII_WORD.findall(text))
        matched = [t for t in terms if (t in words if t.isascii() else t in text)]
        alias = _alias(text)
        if ids & words or (alias and alias in query) or text == query:
            exact.add(entry.pk)
        if matched or entry.pk in exact:
            ranked[entry.pk] = sum(1 + math.log2(1 + len(t)) for t in matched)
    return ranked, exact


def _unit(vector, size):
    value = np.asarray(vector, dtype=np.float32)
    if value.ndim != 1 or not value.size or (size and value.size != size):
        raise ValueError("Unexpected personal memory embedding dimensions")
    norm = float(np.linalg.norm(value))
    if not math.isfinite(norm) or not norm:
        raise ValueError("Invalid personal memory embedding")
    return (value / norm).astype("<f4", copy=False)


def _cache_vector(user_id, entry, stamp, vector):
    # A slow network response must never re-create or re-index an edited/deleted note.
    try:
        Entry.objects.filter(user_id=user_id, pk=entry.pk, revision=entry.revision).update(
            embedding=vector.tobytes(), embedding_stamp=stamp)
    except OperationalError as exc:
        # A cache miss can be repaired on the next search. Prefer an interactive edit or save.
        if not is_lock_error(exc):
            raise


@contextmanager
def _embedding_client(cfg, routes):
    from .personal_embedding import AccountEmbeddings
    from .pipeline import _build_embeddings

    if cfg["base_url"]:
        with personal_services.use_routes(routes), httpx.Client(timeout=httpx.Timeout(_TIMEOUT, connect=1.5)) as http:
            default = _build_embeddings(cfg, http_client=http, timeout=_TIMEOUT)
            yield AccountEmbeddings(default, cfg, timeout=_TIMEOUT)
    else:
        route = routes["embedding"]
        with personal_services.client(route, _TIMEOUT) as http:
            yield _build_embeddings(dict(cfg, base_url=route.base, api_key=route.key), http_client=http, timeout=_TIMEOUT)


def _semantic(user_id, entries, query):
    from .pipeline import _embedding_fingerprint
    cfg = config.embedding_settings()
    routes = personal_services.load_routes(user_id)
    route = routes.get("embedding")
    if not cfg["base_url"] and not route:
        return {}, "keyword"
    stamp = _embedding_fingerprint(cfg if cfg["base_url"] else dict(cfg, base_url=route.base))
    cooldown = f"memory-search:offline:{stamp}:{user_id if route else 'site'}"
    if cache.get(cooldown):
        return {}, "keyword"

    similarities = {}
    try:
        with _embedding_client(cfg, routes) as client:
            needle = _unit(client.embed_query(query), cfg["dimensions"])
            pending = []
            for entry in entries:
                if entry.embedding_stamp == stamp and entry.embedding and len(entry.embedding) == needle.nbytes:
                    vector = np.frombuffer(entry.embedding, dtype="<f4")
                    score = float(np.dot(needle, vector))
                    if math.isfinite(score):
                        similarities[entry.pk] = score
                        continue
                pending.append(entry)
            # Existing agent.md rows are backfilled on use. Persist each successful batch
            # and resume on the next search if a large account exceeds the interactive budget.
            deadline = monotonic() + _TIMEOUT
            batch_size = getattr(client, "_BATCH", None) or client.chunk_size
            for offset in range(0, len(pending), batch_size):
                if offset and monotonic() >= deadline:
                    break
                batch = pending[offset:offset + batch_size]
                vectors = client.embed_documents([entry.text for entry in batch])
                if len(vectors) != len(batch):
                    raise ValueError("Incomplete personal memory embedding batch")
                for entry, raw in zip(batch, vectors, strict=True):
                    vector = _unit(raw, needle.size)
                    _cache_vector(user_id, entry, stamp, vector)
                    similarities[entry.pk] = float(np.dot(needle, vector))
    except (httpx.HTTPError, OpenAIError, OSError, ValueError):
        cache.set(cooldown, True, timeout=20)
    mode = "keyword"
    if similarities:
        mode = "hybrid" if len(similarities) == len(entries) else "hybrid_partial"
    return similarities, mode


def search_memories(user_id, query, *, limit=5):
    """Return at most five current notes plus the catalog revision set used for write preflight."""
    from .retriever import RRF_K

    rows = list(Entry.objects.filter(user_id=user_id))
    revisions = {entry.revision for entry in rows}
    query = query[:1500].strip()
    if not query or not rows:
        return SearchResult([], revisions, "keyword")
    superseded = {e.pk for e in _address_entries(rows)[1:]}
    entries = [e for e in rows if e.pk not in superseded]
    lexical, exact = _lexical(entries, _normal(query))
    semantic, mode = _semantic(user_id, entries, query)
    semantic = {pk: score for pk, score in semantic.items() if score >= _MIN_COSINE}
    fused = {}
    for lane in (lexical, semantic):
        for rank, pk in enumerate(sorted(lane, key=lane.get, reverse=True), 1):
            fused[pk] = fused.get(pk, 0) + 1 / (RRF_K + rank)
    ranked = sorted((e for e in entries if e.pk in fused),
                    key=lambda e: (e.pk in exact, fused[e.pk], semantic.get(e.pk, 0)), reverse=True)
    # Reads, edits and deletes from the other client can overlap a network call.
    live = current_revisions(user_id, [str(e.pk) for e in ranked])
    notes, chars = [], 0
    for entry in ranked:
        if live.get(str(entry.pk)) == str(entry.revision) and chars + len(entry.text) <= 3600:
            notes.append(entry_snapshot(entry))
            chars += len(entry.text)
            if len(notes) >= limit:
                break
    return SearchResult(notes, revisions, mode)
