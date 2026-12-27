"""Text and media retrieval across reused names, mixed old/new indexes and document selections."""
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from langchain_core.documents import Document as Chunk

from kb import keyword_index, pipeline, publication, retriever
from kb.index_batches import text_chunk_ids
from kb.models import Document, DocumentCleanup
from kb.tests.test_document_cleanup import CleanupFixtures


class IndexOwnershipTests(CleanupFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.slug, self.name = self.kb.slug, self.doc.original_name
        self.doc.status = Document.Status.COMPLETED
        self.doc.md_content = "red bearing"
        self.doc.save(update_fields=["status", "md_content"])
        self.model = Mock(chunk_size=4)
        self.model.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]
        self.model.embed_query.return_value = None
        self.enterContext(patch("kb.pipeline._embeddings", return_value=self.model))
        self.enterContext(patch("kb.retriever._embeddings", return_value=self.model))
        self.enterContext(patch("kb.pipeline.embedding_settings", return_value={
            "model": "sample", "base_url": "http://localhost/v1", "dimensions": 2, "api_key": ""}))

    def index(self, doc):
        pipeline.run_indexing(doc.md_content, self.slug, self.name, doc_id=doc.pk)

    def other(self, status="completed"):
        return Document.objects.create(kb=self.kb, original_name=self.name, file_type="txt",
                                       status=status, md_content="blue bearing")

    def search(self, **kwargs):
        return retriever.search(self.slug, "bearing", k=5, rerank_enabled=False, skip_vector=True, **kwargs)

    def test_current_files_remain_searchable_across_all_namesake_states(self):
        self.index(self.doc)
        other = self.other()
        self.index(other)
        self.assertEqual({r["doc_id"] for r in self.search()}, {str(other.pk), str(self.doc.pk)})
        self.assertEqual(keyword_index.get_chunks(self.slug, self.name), [])
        for doc in (self.doc, other):
            rows = keyword_index.get_chunks(self.slug, self.name, document_id=doc.pk)
            self.assertEqual([r["text"] for r in rows], [doc.md_content])
            hits = retriever.search_folder([self.slug], "bearing", k=1, include_graph=False,
                                           selected_documents={self.slug: {self.name: str(doc.pk)}})
            self.assertEqual([r["doc_id"] for r in hits], [str(doc.pk)])
            self.assertTrue(publication.validate_sources(publication.bind_evidence(hits, self.slug), self.user.pk))
        for state in ("pending", "failed", "disabled"):
            Document.objects.filter(pk=other.pk).update(status=state)
            self.assertEqual([r["doc_id"] for r in self.search()], [str(self.doc.pk)])
            self.assertEqual(keyword_index.get_chunks(self.slug, self.name, document_id=other.pk), [])

    def test_old_vector_and_unscoped_keyword_do_not_inherit_replacement_uuid(self):
        removed = uuid4()
        DocumentCleanup.objects.create(document_id=removed, kb_slug=self.slug,
                                       source=self.name, completed_at=timezone.now())
        stale = {"source": self.name, "chunk_id": "ingest-old"}
        live = {"source": self.name, "doc_id": str(self.doc.pk), "chunk_id": "current"}
        keyword_index.add_chunks(self.slug, [Chunk(page_content="secret bearing", metadata=stale)],
                                 ids=["old"], strict=True)
        hits = self.search(vector_rows=[(1, "secret bearing", stale), (2, "red bearing", live)])
        self.assertEqual([r["text"] for r in hits], ["red bearing"])
        self.assertEqual(keyword_index.get_chunks(self.slug, self.name, document_id=self.doc.pk), [])
        self.assertEqual(keyword_index.search(self.slug, "secret"), [])
        with patch("kb.retriever.kb_vectorstore") as store:
            store.return_value.__enter__.return_value._collection.get.return_value = {
                "documents": ["secret bearing", "red bearing"], "metadatas": [stale, live],
                "ids": ["old", "current"]}
            rows = retriever.fetch_doc(self.slug, self.name)
        self.assertEqual([item["text"] for item in publication.bind_evidence(rows, self.slug)], ["red bearing"])

    def test_real_legacy_checkpoints_kept_and_unrelated_ones_dropped(self):
        self.other(status="failed")
        chunks, _ = pipeline._document_text_chunks(self.doc, self.doc.md_content, self.name)
        with pipeline.closing_chroma(pipeline.chroma_client(self.slug)) as client:
            client.get_or_create_collection(pipeline._chroma_collection_name(self.slug), embedding_function=None,
                                            metadata={"embedding_fingerprint": "previous-model"})
        cid = text_chunk_ids(chunks, self.doc.pk, "previous-model")[0]
        old = text_chunk_ids(chunks, uuid4(), "previous-model")[0]
        keyword_index.add_chunks(self.slug, chunks + chunks, ids=[cid, old], strict=True)
        hits = self.search(vector_rows=[(1, "bad", {"source": self.name, "chunk_id": old}),
                                        (2, self.doc.md_content, {"source": self.name, "chunk_id": cid})])
        self.assertEqual([(r["chunk_id"], r["doc_id"]) for r in hits], [(cid, str(self.doc.pk))])
        self.assertEqual(set(hits[0]["via"].split("+")), {"vec", "kw"})

    def test_media_owner_and_neighbours_do_not_cross_files(self):
        other = self.other()
        ids = [str(self.doc.pk), str(other.pk)]
        with patch("kb.retriever.kb_vectorstore") as store:
            store.return_value.__enter__.return_value._collection.query.return_value = {
                "documents": [["red", "blue"]], "metadatas": [[{"source": self.name, "image": "photo.png"}] * 2],
                "distances": [[0.1, 0.1]], "ids": [[f"img-{pk}-photo" for pk in ids]]}
            self.assertEqual([r["doc_id"] for r in retriever._image_lane([self.slug], [1., 0.])], ids)
        rows = [Chunk(page_content=t, metadata={"source": self.name, "doc_id": i})
                for t, i in zip(("first", "other", "last"), (ids[0], ids[1], ids[0]))]
        keyword_index.add_chunks(self.slug, rows, ids=["a", "b", "c"], strict=True)
        adjacent = keyword_index.adjacent_chunks(self.slug, self.name, "a", "next", document_id=ids[0])
        self.assertEqual([r["text"] for r in adjacent], ["last"])
        self.assertEqual(keyword_index.adjacent_chunks(self.slug, self.name, "a", "next", document_id=ids[1]), [])
