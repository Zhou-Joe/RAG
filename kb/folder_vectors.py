"""Derived Chroma index for a folder. Canonical document indices own the vectors."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import logging
from pathlib import Path
import shutil
import threading
from uuid import uuid4

from django.conf import settings
from django.core.files import locks

from .pipeline import CHROMA_LOCK, _chroma_collection_name, chroma_client, chroma_settings, closing_chroma

logger = logging.getLogger(__name__)
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="folder-vectors")
_pending = set()
_guard = threading.Lock()
_writers = threading.local()


@contextmanager
def _lock(path, flags):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        yield locks.lock(handle, flags)


def _replace(path, text):
    temp = path.with_name(f".{path.name}-{uuid4().hex}")
    try:
        temp.write_text(text, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _source(slug):
    return Path(settings.CHROMA_ROOT) / slug


@contextmanager
def source_write(slug, *, blocking=True):
    """Invalidate before the outer write. Nested cleanup helpers share its lock."""
    src = _source(slug)
    held = getattr(_writers, "held", set())
    if src in held:
        yield
        return
    flags = locks.LOCK_EX | (0 if blocking else locks.LOCK_NB)
    with _lock(src / ".folder-source.lock", flags) as acquired:
        if not acquired:
            raise BlockingIOError("Could not lock document vector index")
        _replace(src / ".folder-revision", uuid4().hex)
        _writers.held = held | {src}
        try:
            yield
        finally:
            _writers.held = held


def _stamp(slug, kb_id):
    try:
        return str(kb_id) + ":" + (_source(slug) / ".folder-revision").read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _key(stamp, source):
    return sha256((stamp + "\0" + source).encode()).hexdigest()


def _root():
    return Path(settings.CHROMA_ROOT) / ".folder-index"


def _folder_lock(parent, flags):
    return _lock(_root() / "locks" / f"{parent}.lock", flags)


def _discard_marker(parent):
    # Survive removal of the entire projection, including a cold build that
    # hasn't even created the folder yet. Read/write only under _folder_lock.
    return _root() / "locks" / f"{parent}.discard"


def _discard_version(parent):
    try:
        return _discard_marker(parent).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _client(path):
    from chromadb import PersistentClient
    with CHROMA_LOCK:
        return PersistentClient(path=str(path), settings=chroma_settings())


def _manifest(path):
    try:
        data = json.loads((path / "sources.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) and isinstance(data.get("sources"), dict) else {}


def _copy(slug, stamp, dim, target):
    with closing_chroma(chroma_client(slug)) as source:
        collection = source.get_collection(_chroma_collection_name(slug), embedding_function=None)
        hnsw = (collection.configuration or {}).get("hnsw") or {}
        metric = (collection.metadata or {}).get("hnsw:space", hnsw.get("space", "l2"))
        if metric != "l2":
            return False
        target.delete(where={"folder_child": slug})
        offset = 0
        while True:
            page = collection.get(limit=256, offset=offset, include=["embeddings", "documents", "metadatas"])
            ids = page["ids"]
            if not ids:
                return True
            if len(page["embeddings"][0]) != dim:
                return False
            metas = [{**meta, "folder_child": slug, "folder_chunk": cid,
                      "folder_source": _key(stamp, meta.get("source", ""))}
                     for cid, meta in zip(ids, page["metadatas"])]
            target.upsert(ids=[_key(slug, cid) for cid in ids], embeddings=page["embeddings"],
                          documents=page["documents"], metadatas=metas)
            offset += len(ids)
            if len(ids) < 256:
                return True


def refresh(parent, dim, sources, *, discard_version=None):
    """Copy only changed children in batches, without calling the embedding model."""
    from chromadb.errors import NotFoundError
    path = _root() / str(parent) / str(dim)
    with _folder_lock(parent, locks.LOCK_EX | locks.LOCK_NB) as acquired:
        if not acquired or (discard_version is not None and discard_version != _discard_version(parent)):
            return
        from .retriever import close_kb_vectorstore
        store_slug = path.relative_to(settings.CHROMA_ROOT).as_posix()
        close_kb_vectorstore(store_slug)
        with closing_chroma(_client(path)) as client:
            col = client.get_or_create_collection(_chroma_collection_name(store_slug), embedding_function=None)
            manifest = _manifest(path)
            if manifest.get("collection") != str(col.id):
                manifest = {"collection": str(col.id), "sources": {}}
            ready = manifest["sources"]
            for slug, (kb_id, _) in sources.items():
                src = _source(slug)
                if not (src / "chroma.sqlite3").is_file():
                    continue
                with _lock(src / ".folder-source.lock", locks.LOCK_EX | locks.LOCK_NB) as stable:
                    if not stable:
                        continue
                    stamp = _stamp(slug, kb_id)
                    if not stamp:
                        _replace(src / ".folder-revision", uuid4().hex)
                        stamp = _stamp(slug, kb_id)
                    if ready.get(slug) in (stamp, "skip:" + stamp):
                        continue
                    try:
                        compatible = _copy(slug, stamp, dim, col)
                    except NotFoundError:
                        compatible = False
                    except Exception:
                        logger.warning("Folder index copy skipped for child %s", kb_id, exc_info=True)
                        continue
                    ready[slug] = stamp if compatible else "skip:" + stamp
                    manifest["generation"] = uuid4().hex
                    _replace(path / "sources.json", json.dumps(manifest))


def _schedule(parent, dim, sources, *, discard_version):
    key = (str(_root()), parent, dim)
    with _guard:
        if key in _pending:
            return
        _pending.add(key)

    def run():
        try:
            refresh(parent, dim, sources, discard_version=discard_version)
        except Exception:
            logger.warning("Folder index refresh failed", exc_info=True)
        finally:
            with _guard:
                _pending.discard(key)
    _worker.submit(run)


def query(parent, sources, vector, limit):
    """Return covered children and hits. Others use their canonical index this turn."""
    dim = len(vector)
    path = _root() / str(parent) / str(dim)
    available = {s: item for s, item in sources.items() if (_source(s) / "chroma.sqlite3").is_file()}
    if not available:
        return {}
    hits, skipped = {}, set()
    discard_version = None
    try:
        with _folder_lock(parent, locks.LOCK_SH | locks.LOCK_NB) as acquired:
            if not acquired:
                return {}
            discard_version = _discard_version(parent)
            manifest = _manifest(path)
            ready = manifest.get("sources", {})
            stamps = {s: _stamp(s, item[0]) for s, item in available.items()}
            covered = [s for s, stamp in stamps.items() if stamp and stamp == ready.get(s)]
            skipped = {s for s, stamp in stamps.items() if stamp and ready.get(s) == "skip:" + stamp}
            if covered and (path / "chroma.sqlite3").is_file():
                keys = [_key(stamps[s], name) for s in covered for name in sources[s][1]]
                from .retriever import kb_vectorstore
                store_slug = path.relative_to(settings.CHROMA_ROOT).as_posix()
                with kb_vectorstore(store_slug, generation=manifest["generation"]) as store:
                    col = store._collection
                    if str(col.id) == manifest.get("collection"):
                        rows = col.query(query_embeddings=[vector], n_results=limit,
                                         where={"folder_source": {"$in": keys}}, include=["documents", "metadatas"])
                        hits = {s: [] for s in covered}
                        for rank, (text, meta) in enumerate(zip(rows["documents"][0], rows["metadatas"][0]), 1):
                            slug = meta["folder_child"]
                            if slug in hits and meta.get("source") in sources[slug][1]:
                                hits[slug].append((rank, text, {**meta, "chunk_id": meta["folder_chunk"]}))
                hits = {s: rows for s, rows in hits.items() if _stamp(s, sources[s][0]) == stamps[s]}
    except Exception:
        logger.warning("Folder vector search fell back to child indices", exc_info=True)
        hits = {}
    missing = {s: item for s, item in available.items() if s not in hits and s not in skipped}
    if missing and discard_version is not None:
        _schedule(parent, dim, missing, discard_version=discard_version)
    return hits


def discard(parent, slug=None, *, blocking=True):
    """Purge even interrupted copies. Propagate I/O errors to the deletion outbox."""
    from chromadb.errors import NotFoundError
    from .retriever import close_kb_vectorstore

    folder = _root() / str(parent)
    flags = locks.LOCK_EX | (0 if blocking else locks.LOCK_NB)
    with _folder_lock(parent, flags) as acquired:
        if not acquired:
            raise BlockingIOError("Could not lock folder vector index")
        _replace(_discard_marker(parent), uuid4().hex)
        # A crash after upsert but before manifest replacement leaves orphan
        # chunks. Enumerate actual dimension stores, never trust the manifest
        # as the inventory, and let a failed directory read reach the retry loop.
        try:
            stores = list(folder.iterdir())
        except FileNotFoundError:
            return
        for path in stores:
            if not path.name.isdecimal():
                continue
            store_slug = path.relative_to(settings.CHROMA_ROOT).as_posix()
            close_kb_vectorstore(store_slug)
            if slug is None:
                continue
            manifest = _manifest(path)
            if manifest:
                manifest["sources"].pop(slug, None)
                manifest["generation"] = uuid4().hex
                _replace(path / "sources.json", json.dumps(manifest))
            try:
                (path / "chroma.sqlite3").stat()
            except FileNotFoundError:
                continue
            with closing_chroma(_client(path)) as client:
                try:
                    col = client.get_collection(_chroma_collection_name(store_slug), embedding_function=None)
                except NotFoundError:
                    continue
                col.delete(where={"folder_child": slug})
        if slug is None:
            shutil.rmtree(folder)
