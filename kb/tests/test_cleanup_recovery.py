"""Recovery must be bounded, repeatable and never purge a replacement upload."""
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from langchain_core.documents import Document as Chunk

from kb import keyword_index, pipeline, retriever
from kb.document_bulk_delete import delete_documents
from kb.document_cleanup import run_cleanup
from kb.index_batches import text_chunk_ids
from kb.models import Document, DocumentCleanup, KnowledgeBase
from kb.tests.test_document_cleanup import CleanupFixtures
from kb.views import _derive_unique_slug


class CleanupRecoveryTests(CleanupFixtures, TestCase):
    def test_legacy_namesake_recovery_uses_only_hashes_across_two_interruptions(self):
        name, slug = self.doc.original_name, self.kb.slug
        body = "## Part one\nprivate text\n\n## Part two\nsecond private text"
        Document.objects.filter(pk=self.doc.pk).update(md_content=body, status="completed")
        peer = Document.objects.create(kb=self.kb, original_name=name, status="completed",
                                       md_content="retained", file_type="txt")
        removed, _ = pipeline._document_text_chunks(self.doc, body, name)
        kept, _ = pipeline._document_text_chunks(peer, peer.md_content, name)
        self.assertGreater(len(removed), 1)
        victim_ids = text_chunk_ids(removed, self.doc.pk, "old-model")
        peer_ids = text_chunk_ids(kept, peer.pk, "old-model")
        chunks, ids = removed + kept, victim_ids + peer_ids
        with pipeline.closing_chroma(pipeline.chroma_client(slug)) as client:
            col = client.get_or_create_collection(pipeline._chroma_collection_name(slug), embedding_function=None,
                                                  metadata={"embedding_fingerprint": "old-model"})
            col.upsert(ids=ids, documents=[c.page_content for c in chunks], embeddings=[[1., 0.]] * len(ids),
                       metadatas=[c.metadata for c in chunks])
            keyword_index.add_chunks(slug, chunks, ids=ids, strict=True)
            with self.captureOnCommitCallbacks(execute=False):
                delete_documents(self.user, self.kb, [self.doc.pk])
            job = DocumentCleanup.objects.get(pk=self.doc.pk)
            self.assertEqual(len(job.chunk_hashes), len(removed))
            self.assertNotIn("private text", str(vars(job)))
            with patch("kb.keyword_index.delete_ids", side_effect=PermissionError("locked")):
                self.assertFalse(run_cleanup(job.pk))
            self.assertEqual(set(col.get(include=[])["ids"]), set(peer_ids))
            self.assertEqual(keyword_index.source_ids(slug, name), set(ids))
            self.assertTrue(run_cleanup(job.pk))
            self.assertEqual(keyword_index.source_ids(slug, name), set(peer_ids))
            job.refresh_from_db()
            self.assertEqual((job.chunk_hashes, job.chunk_ids), ([], []))

    def test_same_name_uploaded_during_outage_keeps_its_vectors_and_checkpoint_ids(self):
        slug, source = self.kb.slug, self.doc.original_name
        settings = dict(model="fixture", base_url="http://localhost/v1", dimensions=2, api_key="")
        model = Mock(chunk_size=4)
        model.embed_documents.side_effect = lambda texts: [[1., 0.] for _ in texts]

        def write(doc, body):
            Document.objects.filter(pk=doc.pk).update(status="completed", md_content=body)
            with patch("kb.pipeline._embeddings", return_value=model), \
                    patch("kb.pipeline.embedding_settings", return_value=settings):
                pipeline.run_indexing(body, slug, source, doc_id=doc.pk)
            chunks, _ = pipeline._document_text_chunks(doc, body, source)
            return text_chunk_ids(chunks, doc.pk, pipeline._embedding_fingerprint(settings))[0]

        old = write(self.doc, "original text")
        with patch("kb.retriever.delete_doc_vectors", return_value=False):
            self.remove()
        replacement = Document.objects.create(kb=self.kb, original_name=source, file_type="txt")
        new = write(replacement, "replacement text")
        with pipeline.closing_chroma(pipeline.chroma_client(slug)) as client:
            col = client.get_collection(pipeline._chroma_collection_name(slug), embedding_function=None)
            self.assertEqual(set(col.get(include=[])["ids"]), {old, new})
            self.assertTrue(run_cleanup(self.doc.pk))
            self.assertEqual(col.get(include=[])["ids"], [new])
        self.assertEqual(keyword_index.source_ids(slug, source), {new})
        self.assertEqual(keyword_index.get_chunks(slug, source)[0]["text"], "replacement text")

    def test_legacy_vectors_recovered_when_namesake_only_arrives_after_failed_delete(self):
        from kb.deletion_visibility import document_visible

        slug, name = self.kb.slug, self.doc.original_name
        body = "## Shared\nunchanged\n\n## Old\nremoved passage"
        Document.objects.filter(pk=self.doc.pk).update(status="completed", md_content=body)
        old, _ = pipeline._document_text_chunks(self.doc, body, name)
        old_ids = text_chunk_ids(old, self.doc.pk, "previous-model")
        with pipeline.closing_chroma(pipeline.chroma_client(slug)) as client:
            col = client.get_or_create_collection(pipeline._chroma_collection_name(slug), embedding_function=None,
                                                  metadata={"embedding_fingerprint": "previous-model"})
            col.upsert(ids=old_ids, documents=[c.page_content for c in old], embeddings=[[1., 0.]] * len(old),
                       metadatas=[c.metadata for c in old])
            with patch("kb.retriever.delete_doc_vectors", return_value=False):
                self.remove()
            job = DocumentCleanup.objects.get(pk=self.doc.pk)
            self.assertIsNone(job.completed_at)
            self.assertNotIn("removed passage", str(vars(job)))
            peer = Document.objects.create(kb=self.kb, original_name=name, file_type="txt", status="completed",
                                           md_content="## Shared\nunchanged\n\n## New\nreplacement")
            kept, _ = pipeline._document_text_chunks(peer, peer.md_content, name)
            kept_ids = text_chunk_ids(kept, peer.pk, "previous-model")
            col.upsert(ids=kept_ids, documents=[c.page_content for c in kept], embeddings=[[0., 1.]] * len(kept),
                       metadatas=[{**c.metadata, "doc_id": str(peer.pk)} for c in kept])
            keyword_index.add_chunks(slug, kept, ids=kept_ids, strict=True)
            self.assertTrue(run_cleanup(job.pk))
            self.assertEqual(set(col.get(include=[])["ids"]), set(kept_ids))
        self.assertTrue(document_visible(peer))
        self.assertEqual(keyword_index.source_ids(slug, name), set(kept_ids))

    def test_keyword_only_retry_uses_saved_provenance_and_checkpoint_ids(self):
        slug, name = self.kb.slug, self.doc.original_name
        body = "## First\ntext without provenance\n\n## Second\nlegacy row"
        Document.objects.filter(pk=self.doc.pk).update(status="completed", md_content=body)
        old, _ = pipeline._document_text_chunks(self.doc, body, name)
        fingerprint = pipeline._embedding_fingerprint(pipeline.embedding_settings())
        ids = text_chunk_ids(old, self.doc.pk, fingerprint)
        self.assertEqual(len(ids), 2)
        ids[1] = "legacy-random-id"
        self.doc.provenance.create(chunk_id=ids[1], kb_slug=slug)
        keyword_index.add_chunks(slug, old, ids=ids, strict=True)
        with patch("kb.folder_vectors.source_write", side_effect=BlockingIOError("busy")):
            self.remove()
        peer = Document.objects.create(kb=self.kb, original_name=name, file_type="txt", status="completed",
                                       md_content="replacement")
        kept, _ = pipeline._document_text_chunks(peer, peer.md_content, name)
        kept_ids = text_chunk_ids(kept, peer.pk, fingerprint)
        keyword_index.add_chunks(slug, kept, ids=kept_ids, strict=True, shared_name=True)
        self.assertEqual(keyword_index.source_ids(slug, name), set(ids + kept_ids))
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertEqual(keyword_index.source_ids(slug, name), set(kept_ids))

    def test_failed_keyword_delete_checkpoints_unattributed_ids_before_replacement(self):
        slug, name = self.kb.slug, self.doc.original_name
        self.seed_indexes()
        with patch("kb.keyword_index.delete_doc", return_value=False):
            self.remove()
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertIn("orphan", job.chunk_ids)
        Document.objects.create(kb=self.kb, original_name=name, file_type="txt", status="pending")
        self.assertTrue(run_cleanup(job.pk))
        self.assertFalse(keyword_index.source_ids(slug, name))

    def test_old_job_respects_current_keyword_owner_even_with_a_stale_checkpoint(self):
        slug, name = self.kb.slug, self.doc.original_name
        with self.captureOnCommitCallbacks(execute=False):
            delete_documents(self.user, self.kb, [self.doc.pk])
        peer = Document.objects.create(kb=self.kb, original_name=name, file_type="txt", status="completed")
        DocumentCleanup.objects.filter(pk=self.doc.pk).update(chunk_ids=["replacement-id"], chunk_hashes=[])
        for pk, cid in ((self.doc.pk, "retired-id"), (peer.pk, "replacement-id")):
            chunk = Chunk(page_content="identical passage", metadata={"source": name})
            keyword_index.add_chunks(slug, [chunk], ids=[cid], document_id=pk, shared_name=True, strict=True)
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertEqual(keyword_index.source_owners(slug, name), {"replacement-id": str(peer.pk)})

    def test_inspection_is_read_only_and_forced_retry_reports_failure(self):
        with patch("kb.retriever.delete_doc_vectors", return_value=False) as delete:
            self.remove()
            log = StringIO()
            call_command("retry_document_cleanup", stdout=log)
            self.assertIn("pending=1", log.getvalue())
            self.assertNotIn(self.doc.original_name, log.getvalue())
            call_command("retry_document_cleanup", retry=True, kb="other", stdout=log)
            self.assertEqual(delete.call_count, 1)
            with self.assertRaisesMessage(CommandError, "remain pending"):
                call_command("retry_document_cleanup", retry=True, stdout=log)
            self.assertEqual(delete.call_count, 2)
        call_command("retry_document_cleanup", retry=True, kb=self.kb.slug, stdout=log)
        self.assertIn("completed=1 pending=0", log.getvalue())
        with patch("kb.retriever.delete_doc_vectors") as delete:
            call_command("retry_document_cleanup", retry=True, stdout=log)
            delete.assert_not_called()

    def test_failed_indexes_do_not_block_file_removal_or_leak_cached_neighbors(self):
        Document.objects.filter(pk=self.doc.pk).update(status="completed")
        key = self.kb.slug, self.doc.original_name
        chunks = [Chunk(page_content=text, metadata={"source": key[1]}) for text in ("anchor", "secret")]
        keyword_index.add_chunks(key[0], chunks, ids=["one", "two"], strict=True)
        self.assertEqual(len(keyword_index.get_chunks(*key)), 2)
        self.assertEqual(keyword_index.adjacent_chunks(*key, "one", "next")[0]["text"], "secret")
        with patch("kb.retriever.delete_doc_vectors", return_value=False):
            self.remove()
        self.assertFalse(Path(self.doc.file.path).exists())
        self.assertEqual(keyword_index.source_ids(*key), {"one", "two"})
        self.assertEqual(keyword_index.search(key[0], "secret"), [])
        self.assertEqual(keyword_index.get_chunks(*key), [])
        self.assertEqual(keyword_index.adjacent_chunks(*key, "one", "next"), [])
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertEqual(keyword_index.source_ids(*key), set())

    def test_graph_search_rechecks_the_document_after_embedding(self):
        from kb.graph_retrieval import search_document
        Document.objects.filter(pk=self.doc.pk).update(status="completed")
        with patch("kb.graph_retrieval.kb_vectorstore") as store:
            vector = store.return_value.__enter__.return_value
            vector.embeddings.embed_query.return_value = [1., 0.]
            vector._collection.query.side_effect = lambda **kw: (self.remove(), {"ids": [["old"]]})[1]
            result = search_document(self.doc, "secret", [{"chunk_id": "old", "text": "secret"}])
        self.assertFalse(Document.objects.filter(pk=self.doc.pk).exists())
        self.assertEqual(result["rows"], [])

    def test_locked_original_retry_never_deletes_reused_file_or_new_indexes(self):
        self.seed_indexes()
        with patch.object(self.doc.file.storage, "delete", side_effect=PermissionError("file in use")):
            self.remove()
        job = DocumentCleanup.objects.get(pk=self.doc.pk)
        self.assertTrue(job.index_cleaned)
        self.assertIsNone(job.completed_at)
        self.assertFalse(keyword_index.source_ids(job.kb_slug, job.source))
        replacement = Document.objects.create(kb=self.kb, original_name=job.source, status="completed",
                                               file=job.file_name, file_type="txt")
        Path(replacement.file.path).write_bytes(b"replacement")
        keyword_index.add_chunks(job.kb_slug, [Chunk(page_content="replacement", metadata={"source": job.source})],
                                 ids=["replacement"], strict=True)
        with patch("kb.document_cleanup._clean_indexes") as indexes:
            self.assertTrue(run_cleanup(job.pk))
            indexes.assert_not_called()
        self.assertEqual(Path(replacement.file.path).read_bytes(), b"replacement")
        self.assertEqual(keyword_index.source_ids(job.kb_slug, job.source), {"replacement"})

    def test_empty_child_keyword_failure_reserves_slug_and_does_not_block_markdown(self):
        parent = KnowledgeBase.objects.create(name="Library", slug="library", is_folder=True,
                                              visibility="individual", created_by=self.user)
        self.kb.parent = parent
        self.kb.save()
        md = Path(settings.MD_ROOT) / self.kb.slug
        md.mkdir(parents=True)
        (md / "data.md").write_text("secret")
        with patch("kb.keyword_index.delete_kb", return_value=False), self.captureOnCommitCallbacks(execute=True):
            delete_documents(self.user, parent, [self.doc.pk])
        self.assertFalse(KnowledgeBase.objects.filter(pk=self.kb.pk).exists())
        self.assertFalse(md.exists())
        self.assertEqual(_derive_unique_slug("cleanup.txt"), "cleanup-2")
        self.assertFalse(DocumentCleanup.objects.get(pk=self.doc.pk).index_cleaned)
        with patch("kb.folder_vectors.discard", side_effect=BlockingIOError("busy")):
            self.assertFalse(run_cleanup(self.doc.pk))
        self.assertTrue(DocumentCleanup.objects.get(pk=self.doc.pk).index_cleaned)
        self.assertTrue(run_cleanup(self.doc.pk))
        self.assertEqual(_derive_unique_slug("cleanup.txt"), "cleanup")

    def test_reset_failure_closes_uncached_chroma_handle(self):
        client = Mock(spec=["delete_collection", "close"])
        client.delete_collection.side_effect = PermissionError("Windows sharing violation")
        with patch("kb.retriever.chroma_client", return_value=client), self.assertRaises(PermissionError):
            retriever.reset_kb_collection(self.kb.slug)
        client.close.assert_called_once()

    def test_single_upload_endpoint_is_durable_and_repeated_ajax_is_idempotent(self):
        self.client.force_login(self.user)
        url = reverse("kb:doc_delete", args=[self.kb.slug, self.doc.pk])
        with patch("kb.retriever.delete_doc_vectors", return_value=False), self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["ok"])
        self.assertTrue(self.client.post(url, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()["already_deleted"])
        self.assertEqual(DocumentCleanup.objects.filter(completed_at__isnull=True).count(), 1)
        self.assertTrue(run_cleanup(self.doc.pk))
