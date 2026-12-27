from contextlib import closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.core.files import locks
from django.test import SimpleTestCase, override_settings

from kb import folder_vectors
from kb.pipeline import _chroma_collection_name, chroma_client
from kb.retriever import close_chroma_handles


class FolderIndexTests(SimpleTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(CHROMA_ROOT=root))
        self.enterContext(patch("kb.retriever.embedding_settings", return_value={
            "api_key": "", "model": "test", "base_url": "local", "dimensions": 2}))
        self.enterContext(patch("kb.retriever._embeddings", return_value=Mock()))
        self.queue = self.enterContext(patch("kb.folder_vectors._schedule"))
        self.addCleanup(close_chroma_handles)
        self.sources = {"first": ("id1", {"A.pdf"}), "second": ("id2", {"B.pdf"})}

    def write(self, slug, name, text, vec, cid="same-id"):
        with folder_vectors.source_write(slug), closing(chroma_client(slug)) as client:
            col = client.get_or_create_collection(_chroma_collection_name(slug), embedding_function=None)
            col.upsert(ids=[cid], embeddings=[vec], documents=[text], metadatas=[{"source": name}])

    def search(self):
        return folder_vectors.query("parent", self.sources, [1., 0.], 8)

    def test_incompatible_dimensions_and_distance_use_the_canonical_index(self):
        self.write("first", "A.pdf", "euclidean", [1., 0.])
        with folder_vectors.source_write("second"), closing(chroma_client("second")) as client:
            col = client.get_or_create_collection(_chroma_collection_name("second"), embedding_function=None,
                                                  metadata={"hnsw:space": "cosine"})
            col.upsert(ids=["c"], embeddings=[[0., 1.]], documents=["cosine"], metadatas=[{"source": "B.pdf"}])
        folder_vectors.refresh("parent", 2, self.sources)
        self.assertEqual(set(self.search()), {"first"})
        folder_vectors.refresh("parent", 3, self.sources)
        self.assertEqual(folder_vectors.query("parent", self.sources, [1., 0., 0.], 8), {})
        self.queue.assert_not_called()

    def test_cold_fallback_scoped_query_incremental_replacement_and_removal(self):
        self.write("first", "A.pdf", "opened", [1., 0.])
        self.write("first", "hidden.pdf", "hidden", [1., 0.], "private")
        self.write("second", "B.pdf", "closed", [0., 1.])
        self.assertEqual(self.search(), {})
        self.queue.assert_called_once()
        folder_vectors.refresh("parent", 2, self.sources)
        hits = self.search()
        self.assertEqual([text for _, text, _ in hits["first"]], ["opened"])
        self.assertEqual(hits["second"][0][2]["chunk_id"], "same-id")
        self.write("first", "A.pdf", "updated", [1., 0.])
        self.assertEqual(set(self.search()), {"second"})
        with patch("kb.folder_vectors._copy", wraps=folder_vectors._copy) as copied:
            folder_vectors.refresh("parent", 2, self.sources)
            self.assertEqual([c.args[0] for c in copied.call_args_list], ["first"])
        self.assertEqual([v[1] for v in self.search()["first"]], ["updated"])
        self.sources.pop("first")
        folder_vectors.discard("parent", "first")
        self.assertEqual(set(self.search()), {"second"})
        folder_vectors.discard("parent")
        self.assertEqual(self.search(), {})

    def test_discard_purges_interrupted_copies_without_relying_on_manifest(self):
        self.write("first", "A.pdf", "deleted", [1., 0.])
        self.write("second", "B.pdf", "retained", [0., 1.])
        path = folder_vectors._root() / "parent" / "2"
        name = _chroma_collection_name(".folder-index/parent/2")
        for manifest in (None, "{", '{"sources":[]}', '{"sources":{}}'):
            with self.subTest(manifest=manifest):
                folder_vectors.refresh("parent", 2, self.sources)
                if manifest is None:
                    (path / "sources.json").unlink()
                else:
                    (path / "sources.json").write_text(manifest, encoding="utf-8")
                folder_vectors.discard("parent", "first")
                with closing(folder_vectors._client(path)) as client:
                    rows = client.get_collection(name, embedding_function=None).get(include=["documents"])
                    self.assertEqual(rows["documents"], ["retained"])

    def test_queued_refresh_cannot_recreate_discarded_child_or_cold_folder(self):
        self.write("first", "A.pdf", "before deletion", [1., 0.])
        self.assertEqual(self.search(), {})
        queued = self.queue.call_args
        folder_vectors.discard("parent", "first")
        folder_vectors.refresh(*queued.args, **queued.kwargs)
        self.assertFalse((folder_vectors._root() / "parent").exists())
        # A fresh query for surviving documents can still build the projection.
        self.write("second", "B.pdf", "after deletion", [0., 1.])
        self.sources.pop("first")
        self.assertEqual(self.search(), {})
        fresh = self.queue.call_args
        folder_vectors.refresh(*fresh.args, **fresh.kwargs)
        self.assertEqual(set(self.search()), {"second"})
        folder_vectors.discard("parent")
        folder_vectors.refresh(*fresh.args, **fresh.kwargs)
        self.assertFalse((folder_vectors._root() / "parent").exists())

    def test_lock_and_inventory_errors_are_retryable(self):
        with patch.object(folder_vectors, "_folder_lock", return_value=nullcontext(False)):
            with self.assertRaises(BlockingIOError):
                folder_vectors.discard("parent", "first")
        with patch.object(Path, "iterdir", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                folder_vectors.discard("parent", "first")

    def test_source_write_shares_only_its_own_lock_and_invalidates_once(self):
        with folder_vectors.source_write("first", blocking=False):
            stamp = folder_vectors._stamp("first", "id1")
            with folder_vectors.source_write("first", blocking=False):
                self.assertEqual(folder_vectors._stamp("first", "id1"), stamp)
        with folder_vectors._lock(folder_vectors._source("first") / ".folder-source.lock",
                                  locks.LOCK_EX) as acquired:
            self.assertTrue(acquired)
            with self.assertRaises(BlockingIOError), folder_vectors.source_write("first", blocking=False):
                self.fail("An independent writer must exclude cleanup")
        self.assertEqual(folder_vectors._stamp("first", "id1"), stamp)
