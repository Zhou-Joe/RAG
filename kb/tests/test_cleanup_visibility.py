"""Visibility at each boundary, including stale rows left by pre-outbox deletes."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from kb import keyword_index, publication, retriever
from kb.models import Document, DocumentCleanup, KnowledgeBase, Message
from kb.rag_selection import RagSelection


class CleanupVisibilityTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md",
                                            CHROMA_ROOT=root / "chroma"))
        self.user = get_user_model().objects.create_user("reader")
        self.kb = KnowledgeBase.objects.create(slug="manual", name="Manual", visibility="individual",
                                               created_by=self.user)
        self.doc = Document.objects.create(kb=self.kb, original_name="manual.pdf", status="completed",
                                           md_content="retained")
        self.row = {"source": self.doc.original_name, "kb_slug": self.kb.slug, "doc_id": str(self.doc.pk),
                    "text": "retained", "section": "", "chunk_id": "live"}
        self.keyword = self.enterContext(patch("kb.keyword_index.search", wraps=keyword_index.search))
        store = self.enterContext(patch("kb.retriever.kb_vectorstore"))
        self.collection = store.return_value.__enter__.return_value._collection
        self.enterContext(patch("kb.retriever._embeddings")).return_value.embed_query.return_value = None
        self.enterContext(patch("kb.rerank.rerank_settings", return_value={"enabled": True}))

    def replace(self):
        Document.objects.filter(pk=self.doc.pk).delete()
        return Document.objects.create(kb=self.kb, original_name=self.doc.original_name, status="completed",
                                       md_content="new unrelated content")

    def test_legacy_orphans_filtered_before_rerank_and_fetch(self):
        stale = {"source": "gone.txt", "section": "", "text": "secret", "chunk_id": "orphan"}
        self.keyword.return_value = [stale, self.row]
        self.collection.get.return_value = {"documents": ["secret", "retained"],
                                            "metadatas": [stale, self.row], "ids": ["orphan", "live"]}
        with patch("kb.rerank.rerank") as rerank:
            hits = retriever.search(self.kb.slug, "query", k=3, vector_rows=[(1, "secret", stale)])
            rerank.assert_not_called()
        for rows in (hits, retriever.fetch_doc(self.kb.slug)):
            self.assertEqual([(r["text"], r["doc_id"]) for r in rows], [("retained", str(self.doc.pk))])

    def test_same_name_replacement_during_standalone_rerank(self):
        self._replace_during_rerank(folder=False)

    def test_same_name_replacement_during_global_rerank(self):
        self._replace_during_rerank(folder=True)

    def test_replacement_during_keyword_read_is_not_sent_to_reranker(self):
        def swap(*args, **kwargs):
            self.replace()
            return [self.row, dict(self.row, text="second hit", chunk_id="second")]

        self.keyword.side_effect = swap
        with patch("kb.rerank.rerank") as rerank:
            hits = retriever.search_folder([self.kb.slug], "query", k=2, include_graph=False)
        rerank.assert_not_called()
        self.assertEqual(hits, [])

    def _replace_during_rerank(self, *, folder):
        def swap(*args, **kwargs):
            self.replace()
            return [{"index": 0, "relevance_score": 1.0}]

        self.keyword.return_value = [self.row, dict(self.row, text="other hit", chunk_id="second")]
        with patch("kb.rerank.rerank", side_effect=swap) as rerank:
            if folder:
                hits = retriever.search_folder([self.kb.slug], "query", k=2, include_graph=False)
            else:
                hits = retriever.search(self.kb.slug, "query", k=2, skip_vector=True)
        rerank.assert_called_once()
        self.assertEqual(hits, [])

    def test_fetch_does_not_stamp_new_uuid_on_old_content(self):
        def swap(**kwargs):
            self.replace()
            return {"documents": ["secret"], "metadatas": [{"source": self.doc.original_name}], "ids": ["old"]}

        self.collection.get.side_effect = swap
        self.assertEqual(retriever.fetch_doc(self.kb.slug, self.doc.original_name), [])
        self.collection.get.assert_called_once()

    def test_image_uuid_wins_over_reused_source(self):
        new = self.replace()
        meta = {"source": new.original_name, "image": "drawing.png"}
        self.collection.query.return_value = {
            "documents": [["secret", "new"]], "metadatas": [[meta, meta]], "distances": [[0.1, 0.2]],
            "ids": [[f"img-{self.doc.pk}-old", f"img-{new.pk}-live"]]}
        hits = retriever._image_lane([self.kb.slug], [1.0])
        self.assertEqual([(r["text"], r["doc_id"]) for r in hits], [("new", str(new.pk))])

    def test_old_candidate_or_evidence_never_falls_back_to_reused_name(self):
        new = self.replace()
        DocumentCleanup.objects.create(document_id=self.doc.pk, kb_slug=self.kb.slug,
                                       source=self.doc.original_name, completed_at=timezone.now())
        rows = [self.row, dict(self.row, doc_id=""), dict(self.row, doc_id=str(new.pk),
                                                          text=new.md_content, chunk_id="new")]
        bound = publication.bind_evidence(rows, self.kb.slug)
        self.assertEqual([(ev["doc_id"], ev["text"]) for ev in bound], [(str(new.pk), new.md_content)])
        selection = RagSelection(lambda kb: True, [], [])
        with self.assertNumQueries(1):
            selection.discover(rows, [self.kb.slug])
        self.assertEqual([it["snapshot"]["text"] for it in selection.candidates.values()], [new.md_content])

    def test_pending_cleanup_blocks_saved_candidate_and_cached_citation(self):
        selection = RagSelection(lambda kb: True, [], [])
        selection.discover([self.row], [self.kb.slug])
        cache = {}
        self.assertTrue(publication.visible_citations([self.row], self.user, cache))
        DocumentCleanup.objects.create(document_id=uuid4(), kb_slug=self.kb.slug, source=self.doc.original_name)
        resumed = RagSelection(lambda kb: True, [], [], saved=selection.snapshot())
        self.assertIn("error", json.loads(resumed.read(["C1"])))
        self.assertFalse(publication.visible_citations([self.row], self.user, cache))
        self.assertEqual(publication.bind_evidence([self.row], self.kb.slug), [])
        self.keyword.return_value = [self.row]
        self.assertEqual(retriever.search(self.kb.slug, "query", k=1, skip_vector=True), [])

    def test_deletion_during_keyword_validation_prevents_release(self):
        evidence = publication.bind_evidence([self.row] * 3, self.kb.slug)

        def swap(*args, **kwargs):
            self.replace()
            return [self.row]

        with patch("kb.keyword_index.get_chunks", side_effect=swap) as read:
            self.assertFalse(publication.validate_sources(evidence, self.user.pk))
        read.assert_called_once()

    def test_history_rechecks_after_slow_chunk_read(self):
        def swap(*args, **kwargs):
            self.replace()
            return [self.row]

        citation = dict(self.row, selected_chunk_ids=["live"])
        with patch("kb.keyword_index.get_chunks", side_effect=swap) as read:
            self.assertFalse(publication.visible_citations([citation], self.user))
        read.assert_called_once_with(self.kb.slug, self.doc.original_name, document_id=self.doc.pk)

    def test_cached_citations_follow_current_folder_grants_even_for_contributors(self):
        reader = get_user_model().objects.create_user("contributor")
        folder = KnowledgeBase.objects.create(name="Project", slug="project", is_folder=True,
                                              created_by=self.user)
        folder.contributors.add(reader)
        self.kb.parent = folder
        self.kb.visibility = "shared"
        self.kb.save()
        cache = {}
        self.assertTrue(publication.visible_citations([self.row], reader, cache))
        KnowledgeBase.objects.filter(pk=folder.pk).update(visibility="individual")
        self.assertFalse(publication.visible_citations([self.row], reader, cache))
        self.assertTrue(publication.visible_citations([self.row], self.user))

    def test_history_rechecks_reader_permissions_after_image_read(self):
        def revoke(*args):
            get_user_model().objects.filter(pk=self.user.pk).update(is_active=False)
            return "image"

        snapshot = dict(self.row, image="photo.png", image_digest="image",
                        document_digest=publication.digest(self.doc.md_content))
        with patch("kb.publication.image_source_digest", side_effect=revoke) as read:
            self.assertFalse(publication.visible_citations([dict(self.row, image_snapshots=[snapshot])], self.user))
        read.assert_called_once()

    def test_publication_access_batches_all_documents(self):
        docs = [Document.objects.create(kb=self.kb, original_name=f"{i}.pdf", status="completed")
                for i in range(8)]
        ids = [str(doc.pk) for doc in docs]
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(publication.documents_readable(ids, self.user.pk))
            self.assertTrue(publication.visible_citations([{"doc_id": pk} for pk in ids], self.user))
        self.assertEqual(sum('FROM "kb_document"' in query["sql"] for query in queries), 2)

    def test_open_image_read_does_not_deliver_after_deletion(self):
        def read(*args):
            self.replace()
            return {"type": "image", "base64": "still-readable"}

        selection = RagSelection(lambda kb: True, [], [], image_reader=read)
        selection.discover([dict(self.row, type="image", image="photo.png")], [self.kb.slug])
        with patch("kb.publication.image_source_digest", return_value="unchanged"):
            self.assertIn("error", json.loads(selection.read(["C1"])))
        self.assertFalse(selection.loaded)

    def test_cleanup_queries_do_not_scale_with_folder_children(self):
        libraries = [KnowledgeBase.objects.create(slug=f"child-{i}", name=f"C{i}") for i in range(8)]
        docs = [Document.objects.create(kb=kb, status="completed", original_name="manual.pdf") for kb in libraries]
        for i, doc in enumerate(docs):
            chunk = SimpleNamespace(metadata={"source": doc.original_name}, page_content=f"document {i}")
            keyword_index.add_chunks(doc.kb.slug, [chunk], ids=[str(i)], strict=True)
        with CaptureQueriesContext(connection) as queries:
            hits = retriever.search_folder([kb.slug for kb in libraries], "document", k=8,
                                           include_graph=False, rerank_enabled=False)
        self.assertEqual({r["doc_id"] for r in hits}, {str(doc.pk) for doc in docs})
        self.assertLessEqual(sum("kb_documentcleanup" in query["sql"] for query in queries), 2)


class CleanupStreamTests(TransactionTestCase):
    def stream(self, *, before_answer, revoke=False, buffered=False):
        user = get_user_model().objects.create_user("stream-reader")
        owner = get_user_model().objects.create_user("stream-owner")
        kb = KnowledgeBase.objects.create(name="Stream manual", slug="stream-manual", created_by=owner)
        doc = Document.objects.create(kb=kb, original_name="manual.pdf", status="completed")
        self.client.force_login(user)
        self.async_client.cookies = self.client.cookies

        async def change_source():
            if revoke:
                await KnowledgeBase.objects.filter(pk=kb.pk).aupdate(visibility="individual")
            else:
                await Document.objects.filter(pk=doc.pk).adelete()

        class Agent:
            async def astream_events(self, *args, **kwargs):
                yield {"event": "on_chat_model_start", "data": {}}
                if before_answer:
                    await change_source()
                first = "stale answer" if buffered else "stale answer\n\n"
                yield {"event": "on_chat_model_stream", "data": {"chunk": SimpleNamespace(content=first)}}
                if not before_answer:
                    await change_source()
                    if not buffered:
                        yield {"event": "on_chat_model_stream",
                               "data": {"chunk": SimpleNamespace(content="revoked paragraph\n\n")}}
                yield {"event": "on_chat_model_end", "data": {"output": SimpleNamespace(
                    content="stale answer", tool_calls=[], response_metadata={"finish_reason": "stop"})}}

        def build(*args, **kwargs):
            kwargs["citations"].append({"doc_id": str(doc.pk), "source": doc.original_name})
            return Agent()

        async def consume():
            response = await self.async_client.post(reverse("kb:stream"), {
                "message": "find instructions", "thread_id": "stream-delete", "kb_slug": kb.slug})
            return b"".join([part async for part in response.streaming_content]).decode()

        with patch("kb.agent._build_agent", side_effect=build), \
                patch("kb.config.llm_settings", return_value={"qa_enhance": False}):
            wire = asyncio.run(consume())
        self.assertIn("source_changed", wire)
        answer = Message.objects.get(conversation__thread_id="stream-delete", role="ai")
        self.assertEqual(answer.completion_status, "incomplete")
        self.assertEqual(answer.citations, [])
        self.assertEqual(answer.content, "")
        return wire

    def test_revoked_text_source_is_blocked_before_first_token(self):
        self.assertNotIn("stale answer", self.stream(before_answer=True))

    def test_revoked_stream_does_not_save_partial_text_without_its_sources(self):
        wire = self.stream(before_answer=False)
        self.assertIn("stale answer", wire)
        self.assertNotIn("revoked paragraph", wire)
        self.assertLess(wire.index("stale answer"), wire.index("source_changed"))

    def test_private_library_stops_publication_before_first_citation(self):
        wire = self.stream(before_answer=True, revoke=True)
        self.assertNotIn("manual.pdf", wire)
        self.assertNotIn("stale answer", wire)

    def test_revoked_permission_blocks_next_paragraph(self):
        wire = self.stream(before_answer=False, revoke=True)
        self.assertIn("stale answer", wire)
        self.assertNotIn("revoked paragraph", wire)

    def test_buffered_prose_is_checked_again_at_model_end(self):
        self.assertNotIn("stale answer", self.stream(before_answer=False, revoke=True, buffered=True))
