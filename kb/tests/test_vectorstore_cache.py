"""kb.retriever 的向量库客户端缓存：有上限，淘汰时关掉空闲客户端，租期内不被关。

线上事故：综合检索挨个打开每个知识库的 Chroma 客户端且永不关闭，每个常驻
约 11 个文件句柄，到第 95 个就把容器的 1024 句柄用光，此后全站 500。
"""
import contextlib
import errno
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase

from kb import folder_vectors, pipeline, retriever
from kb.search_coverage import track_coverage


class _Client:
    def __init__(self, store):
        self.store, self.closed = store, False

    def close(self):
        self.closed = True

    def delete_collection(self, name):
        self.deleted = name


class _Store:
    """langchain Chroma 的替身：记下自己被关过没有，关了以后再用就报错。"""
    instances: list = []

    def __init__(self, **kwargs):
        self.client = _Client(self)
        self.embeddings = kwargs.get("embedding_function")
        self.queries = 0
        _Store.instances.append(self)

    @property
    def _client(self):
        return self.client

    @property
    def _collection(self):
        if self.client.closed:
            raise RuntimeError("collection is closed")
        return self

    def query(self, **kwargs):
        self.queries += 1
        return {"ids": [["c1"]], "documents": [["text"]], "metadatas": [[{"source": "a.pdf"}]]}

    def get(self, **kwargs):
        return {"ids": ["c1"], "documents": ["text"], "metadatas": [{}]}


@contextlib.contextmanager
def fake_chroma(api_key="a"):
    with patch("kb.retriever.Chroma", _Store), \
         patch("kb.retriever.embedding_settings",
               return_value={"api_key": api_key, "base_url": "http://x", "model": "m"}), \
         patch("kb.retriever._embeddings", return_value=None), \
         patch("kb.retriever._kb_persist_dir", return_value=Path("/nowhere")), \
         patch("kb.retriever.chroma_settings", return_value=None):
        yield


def _try_cache_access(*, evict=False):
    """在另一线程探测同一把 RLock，不靠 sleep 或调度时机判断锁是否被占用。"""
    if not retriever._VS_LOCK.acquire(blocking=False):
        return False
    try:
        if evict:
            retriever.get_kb_vectorstore("replacement")
        return True
    finally:
        retriever._VS_LOCK.release()


class VectorStoreCacheTests(SimpleTestCase):
    def setUp(self):
        retriever._VS_CACHE.clear()
        retriever._EMB_FINGERPRINT = None
        _Store.instances.clear()

    def test_cache_is_bounded_and_the_least_recently_used_client_is_closed(self):
        size = retriever._VS_CACHE_SIZE
        with fake_chroma():
            opened = [retriever.get_kb_vectorstore(f"kb-{i}") for i in range(size + 10)]
            self.assertEqual(len(retriever._VS_CACHE), size)
            self.assertEqual([store.client.closed for store in opened[:10]], [True] * 10)
            self.assertFalse(any(store.client.closed for store in opened[10:]))
            # 再要一个已被淘汰的库：拿到的是新实例，上限不变
            again = retriever.get_kb_vectorstore("kb-0")
            self.assertIsNot(again, opened[0])
            self.assertEqual(len(retriever._VS_CACHE), size)

    def test_small_file_limit_reserves_half_the_process_and_evicts_before_open(self):
        with patch.object(retriever, "_file_limit", return_value=256):
            self.assertEqual(retriever._cache_size(), 8)
        with fake_chroma(), patch.object(retriever, "_VS_CACHE_SIZE", 1):
            first = retriever.get_kb_vectorstore("first")

            def open_next(**kwargs):
                self.assertTrue(first.client.closed)
                return _Store(**kwargs)

            with patch.object(retriever, "Chroma", side_effect=open_next):
                retriever.get_kb_vectorstore("next")

    def test_pressure_frees_only_idle_stores_and_refuses_open_if_still_low(self):
        with fake_chroma(), retriever.kb_vectorstore("busy") as busy:
            idle = retriever.get_kb_vectorstore("idle")
            with patch.object(retriever, "_file_pressure", return_value=True):
                with self.assertRaises(OSError):
                    retriever.get_kb_vectorstore("new")
                self.assertEqual(len(_Store.instances), 2)
                self.assertTrue(idle.client.closed)
                busy._collection.query()
            self.assertFalse(retriever.get_kb_vectorstore("new").client.closed)

    def test_live_file_count_can_trigger_pressure_before_cache_limit(self):
        with patch.object(retriever, "_FD_DIR", "/fake"), patch.object(retriever, "_file_limit", return_value=256), \
                patch("kb.retriever.os.listdir", side_effect=[range(50), range(210), OSError(24, "full")]):
            self.assertFalse(retriever._file_pressure())
            self.assertTrue(retriever._file_pressure())
            self.assertTrue(retriever._file_pressure())

    def test_waiting_for_capacity_releases_the_lock_and_opens_the_same_library(self):
        waiting = threading.Event()

        def pressure():
            waiting.set()
            return "busy" in retriever._VS_CACHE

        def query():
            with retriever.kb_vectorstore("last") as store:
                return store._collection.query()["ids"]

        with fake_chroma(), ThreadPoolExecutor(max_workers=1) as pool:
            with patch.object(retriever, "_file_pressure", side_effect=pressure):
                with retriever.kb_vectorstore("busy") as busy:
                    waiting.clear()
                    future = pool.submit(query)
                    self.assertTrue(waiting.wait(timeout=5))
                    self.assertFalse(busy.client.closed)
                self.assertEqual(future.result(timeout=5), [["c1"]])
                self.assertTrue(busy.client.closed)
                self.assertIn("last", retriever._VS_CACHE)

    def test_real_open_failure_is_retried_only_for_descriptor_exhaustion(self):
        open_store = Mock(side_effect=[OSError(errno.EMFILE, "full"), _Store(), PermissionError()])
        with retriever.kb_vectorstore("first", opener=open_store) as store:
            self.assertEqual(store._collection.query()["ids"], [["c1"]])
        with self.assertRaises(PermissionError), retriever.kb_vectorstore("next", opener=open_store):
            self.fail("permissions must still be enforced")
        self.assertEqual(open_store.call_count, 3)

    def test_a_leased_client_is_not_closed_while_other_searches_evict(self):
        size = retriever._VS_CACHE_SIZE
        with fake_chroma():
            with retriever.kb_vectorstore("leased") as held:
                for i in range(size + 5):
                    retriever.get_kb_vectorstore(f"other-{i}")
                self.assertIs(retriever._VS_CACHE["leased"].store, held)
                held._collection.query()
            # 归还后又有新库进来，它才可以被淘汰
            retriever.get_kb_vectorstore("after")
            self.assertNotIn("leased", retriever._VS_CACHE)
            self.assertTrue(held.client.closed)

    def test_cache_exceeds_its_bound_only_while_every_entry_is_leased(self):
        size = retriever._VS_CACHE_SIZE
        with fake_chroma():
            with contextlib.ExitStack() as leases:
                for i in range(size):
                    leases.enter_context(retriever.kb_vectorstore(f"leased-{i}"))
                extra = retriever.get_kb_vectorstore("extra")  # 全在用：谁都不关
                self.assertEqual(len(retriever._VS_CACHE), size + 1)
                self.assertFalse(any(store.client.closed for store in _Store.instances))
                self.assertIs(retriever._VS_CACHE["extra"].store, extra)
            # 租约归还后，缓存收回上限
            retriever.get_kb_vectorstore("extra")
            self.assertEqual(len(retriever._VS_CACHE), size)
            self.assertFalse(extra.client.closed)

    def test_changing_embedding_settings_closes_idle_clients_and_retires_leased_ones(self):
        with fake_chroma(api_key="old"):
            idle = retriever.get_kb_vectorstore("idle")
            with retriever.kb_vectorstore("busy") as busy:
                with fake_chroma(api_key="new"):
                    fresh = retriever.get_kb_vectorstore("idle")
                self.assertTrue(idle.client.closed)
                self.assertIsNot(fresh, idle)
                busy._collection.query()  # 旧配置的实例把手上的查询做完
            self.assertTrue(busy.client.closed)  # 归还后才关
            self.assertNotIn("busy", retriever._VS_CACHE)

    def test_close_kb_vectorstore_defers_while_leased(self):
        with fake_chroma():
            with retriever.kb_vectorstore("kb") as held:
                retriever.close_kb_vectorstore("kb")
                self.assertFalse(held.client.closed)
            self.assertTrue(held.client.closed)
            store = retriever.get_kb_vectorstore("kb")
            retriever.close_kb_vectorstore("kb")
            self.assertTrue(store.client.closed)

    def test_reset_closes_only_the_reset_library(self):
        with fake_chroma():
            keep = retriever.get_kb_vectorstore("keep")
            gone = retriever.get_kb_vectorstore("gone")
            retriever.reset_kb_collection("gone")
            self.assertEqual(gone.client.deleted, retriever._chroma_collection_name("gone"))
            self.assertTrue(gone.client.closed)
            self.assertFalse(keep.client.closed)
            self.assertNotIn("gone", retriever._VS_CACHE)

    def test_document_vector_delete_closes_its_raw_client(self):
        from chromadb.errors import NotFoundError
        raw = _Client(None)
        raw.get_collection = lambda name: (_ for _ in ()).throw(NotFoundError(name))
        with patch("kb.retriever.chroma_client", return_value=raw), \
             patch("kb.keyword_index.delete_doc", return_value=True):
            self.assertTrue(retriever.delete_doc_vectors("kb", "a.pdf"))
        self.assertTrue(raw.closed)

    def test_folder_copy_serializes_client_lifecycle_with_cache_eviction(self):
        self.assertIs(retriever._VS_LOCK, pipeline.CHROMA_LOCK)
        access = {}
        raw = Mock()
        collection = raw.get_collection.return_value
        collection.configuration = collection.metadata = {}

        def open_client(**kwargs):
            access["open"] = worker.submit(_try_cache_access).result(timeout=5)
            return raw

        def read(**kwargs):
            access["read"] = worker.submit(_try_cache_access, evict=True).result(timeout=5)
            return {"ids": []}

        def close():
            access["close"] = worker.submit(_try_cache_access).result(timeout=5)

        collection.get.side_effect = read
        raw.close.side_effect = close
        with fake_chroma(), ThreadPoolExecutor(max_workers=1) as worker, \
             patch("kb.retriever._VS_CACHE_SIZE", 1), \
             patch("kb.pipeline._kb_persist_dir", return_value=Path("/nowhere")), \
             patch("chromadb.PersistentClient", side_effect=open_client):
            cached = retriever.get_kb_vectorstore("child")
            self.assertTrue(folder_vectors._copy("child", "stamp", 2, Mock()))
            self.assertEqual(access, {"open": False, "read": True, "close": False})
            self.assertTrue(cached.client.closed)


class SearchLeaseTests(TestCase):
    def libraries(self, slugs):
        from kb.models import Document, KnowledgeBase
        libraries = KnowledgeBase.objects.bulk_create([KnowledgeBase(name=slug, slug=slug) for slug in slugs])
        Document.objects.bulk_create([Document(kb=kb, original_name="a.pdf", status="completed") for kb in libraries])

    def test_unresolved_pressure_marks_keyword_only_results_as_incomplete(self):
        self.libraries(["limited"])
        retriever._VS_CACHE.clear()
        row = {"source": "a.pdf", "section": "", "text": "fallback", "chunk_id": "c"}
        with fake_chroma(), patch.object(retriever, "_OPEN_WAIT_SECONDS", 0), \
                patch.object(retriever, "_file_pressure", return_value=True), \
                patch.object(retriever, "_merge_graph"), patch("kb.keyword_index.search", return_value=[row]), \
                self.assertLogs("kb.retriever", level="WARNING"), track_coverage() as coverage:
            results = retriever.search("limited", "query", k=3, rerank_enabled=False)
        self.assertEqual([r["via"] for r in results], ["kw"])
        self.assertEqual(coverage.gaps, {("语义", "limited")})

    def test_small_cache_returns_identical_hits_from_all_libraries(self):
        slugs = [f"library-{i}" for i in range(59)]
        self.libraries(slugs)
        retriever._VS_CACHE.clear()
        with fake_chroma(), patch.object(retriever, "_embeddings") as embedding, \
                patch("kb.keyword_index.search", return_value=[]), track_coverage() as coverage:
            embedding.return_value.embed_query.return_value = [0.1, 0.2]
            with patch.object(retriever, "_VS_CACHE_SIZE", 8):
                small = retriever.search_folder(slugs, "query", k=59, include_graph=False, rerank_enabled=False)
            with patch.object(retriever, "_VS_CACHE_SIZE", 24):
                large = retriever.search_folder(slugs, "query", k=59, include_graph=False, rerank_enabled=False)
            self.assertEqual([r["kb_slug"] for r in small], slugs)
            self.assertEqual(small, large)
            self.assertFalse(coverage.gaps)
        retriever.close_chroma_handles()

    def test_search_keeps_its_client_across_the_remote_embedding_call(self):
        """嵌入是远程调用：期间别的检索把缓存挤一遍，这个库的客户端也不能被关。"""
        retriever._VS_CACHE.clear()
        retriever._EMB_FINGERPRINT = None
        self.libraries(["leased"])

        class Embeddings:
            def embed_query(self, text):
                for i in range(retriever._VS_CACHE_SIZE + 5):
                    retriever.get_kb_vectorstore(f"neighbour-{i}")
                return [0.1, 0.2]

        with fake_chroma(), \
             patch("kb.retriever._embeddings", return_value=Embeddings()), \
             patch("kb.keyword_index.search", return_value=[]):
            with self.assertNoLogs("kb.retriever", level="WARNING"):
                results = retriever.search("leased", "query", k=3)
        self.assertEqual([row["text"] for row in results], ["text"])
        retriever.close_chroma_handles()


class PipelineWriterTests(SimpleTestCase):
    def setUp(self):
        _Store.instances.clear()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch("kb.pipeline.Chroma", _Store))
        self.stack.enter_context(patch("kb.pipeline._embeddings"))
        self.stack.enter_context(patch("kb.pipeline.chroma_settings"))
        self.stack.enter_context(patch("kb.pipeline._kb_persist_dir", return_value=Path("/nowhere")))

    def test_writer_handle_is_closed_after_use_even_on_error(self):
        with pipeline._chroma_writer("kb") as vs:
            self.assertFalse(vs.client.closed)
        self.assertTrue(vs.client.closed)
        with self.assertRaises(ValueError):
            with pipeline._chroma_writer("kb") as vs2:
                raise ValueError("indexing failed")
        self.assertTrue(vs2.client.closed)

    def test_writer_locks_client_creation_and_close_but_not_indexing(self):
        access = []

        def open_store(**kwargs):
            access.append(worker.submit(_try_cache_access).result(timeout=5))
            store = _Store(**kwargs)
            store.client.close = lambda: access.append(worker.submit(_try_cache_access).result(timeout=5))
            return store

        with ThreadPoolExecutor(max_workers=1) as worker, \
             patch("kb.pipeline.Chroma", side_effect=open_store):
            with pipeline._chroma_writer("kb"):
                access.append(worker.submit(_try_cache_access).result(timeout=5))
        self.assertEqual(access, [False, True, False])
