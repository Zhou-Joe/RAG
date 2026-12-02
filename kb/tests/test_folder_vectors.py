from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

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
