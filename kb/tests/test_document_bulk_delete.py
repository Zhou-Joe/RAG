from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import Http404
from django.test import TestCase, override_settings

from kb.document_bulk_delete import delete_documents
from kb.models import (Document, FeedRecord, KbTracker, KnowledgeBase, KnowledgeFeed, SharePointFile,
                       SharePointSource, TrackerItem, TrackerRow)
from kb.pipeline import _document_text_chunks, doc_image_dir
from kb.provenance import _meta_dir


class DocumentBulkDeleteTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md",
                                            CHROMA_ROOT=root / "chroma"))
        self.reset = self.enterContext(patch("kb.retriever.reset_kb_collection"))
        self.delete_source = self.enterContext(patch("kb.retriever.delete_doc_vectors"))
        self.delete_keywords = self.enterContext(patch("kb.keyword_index.delete_kb"))
        self.retry = self.enterContext(patch("kb.tracker.run_extraction_async"))
        self.user = get_user_model().objects.create_user("bulk-owner")
        self.kb = KnowledgeBase.objects.create(slug="folder", name="Folder", is_folder=True,
                                               visibility="individual", created_by=self.user)

    def child(self, slug):
        return KnowledgeBase.objects.create(slug=slug, name=slug, parent=self.kb, created_by=self.user,
                                            purpose=self.kb.purpose)

    def doc(self, kb, name="manual.txt", *, item=None, synced=False):
        doc = Document(kb=kb, original_name=name, tracker_item=item, status="completed", chunk_count=4, file_type="txt")
        path = "sharepoint/" + doc.pk.hex + "/" + name if synced else name
        doc.file.save(path, ContentFile(b"manual content"))
        return doc

    def pair(self):
        self.kb.purpose = KnowledgeBase.Purpose.SHAREPOINT
        self.kb.save()
        source = SharePointSource.objects.create(kb=self.kb, provider="local")
        first = self.doc(self.child("spfile-1"), synced=True)
        second = self.doc(self.child("spfile-2"), synced=True)
        Document.objects.filter(pk=second.pk).update(status="pending")
        item = SharePointFile.objects.create(source=source, current=first, pending=second, remote_id="a" * 64,
                                              current_version="a", pending_version="b", paused=True)
        return item, first, second

    def test_cleanup_recounts_nonempty_children_and_removes_empty_ones(self):
        old = self.doc(self.child("empty"))
        other = self.child("shared")
        disabled = self.doc(other, "disabled.txt")
        Document.objects.filter(pk=disabled.pk).update(status="disabled")
        retained = self.doc(other)
        for folder in (doc_image_dir(old.pk), _meta_dir(old.pk)):
            folder.mkdir(parents=True)
            (folder / "data").write_text("data")
        with self.captureOnCommitCallbacks(execute=True):
            count = delete_documents(self.user, self.kb, [old.pk, str(old.pk), disabled.pk])
            self.assertTrue(Path(old.file.path).exists())
            self.reset.assert_not_called()
        self.assertEqual(count, 2)
        self.assertFalse(KnowledgeBase.objects.filter(pk=old.kb_id).exists())
        self.assertFalse(doc_image_dir(old.pk).exists())
        self.assertFalse(_meta_dir(old.pk).exists())
        self.assertFalse(Path(old.file.path).exists())
        self.assertFalse(Path(disabled.file.path).exists())
        self.assertTrue(Path(retained.file.path).exists())
        self.assertEqual(self.kb.aggregate_counts(), (1, 4))
        self.reset.assert_called_once_with("empty")
        self.delete_keywords.assert_called_once_with("empty")
        self.delete_source.assert_called_once_with("shared", "disabled.txt")

    def test_standalone_kb_survives_its_last_file_and_empty_selection(self):
        kb = KnowledgeBase.objects.create(name="flat", slug="flat", visibility="individual", created_by=self.user,
                                          doc_count=1, chunk_count=4)
        doc = self.doc(kb)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(delete_documents(self.user, kb, []), 0)
            self.assertEqual(delete_documents(self.user, kb, [doc.pk]), 1)
        kb.refresh_from_db()
        self.assertEqual(kb.aggregate_counts(), (0, 0))
        self.delete_source.assert_called_once_with("flat", doc.original_name)

    def test_shared_filename_only_drops_selected_document_vectors_and_keeps_shared_file(self):
        from kb.index_batches import text_chunk_ids

        kb = self.child("legacy")
        removed = self.doc(kb)
        Document.objects.filter(pk=removed.pk).update(md_content="data")
        sibling = Document.objects.create(kb=kb, original_name=removed.original_name, file=removed.file.name,
                                          status="completed", md_content="data", file_type="txt")
        chunks, _ = _document_text_chunks(removed, "data", removed.original_name)
        target = text_chunk_ids(chunks, removed.pk, "fingerprint")
        retained = text_chunk_ids(chunks, sibling.pk, "fingerprint")
        with patch("kb.pipeline.chroma_client") as client, patch("kb.keyword_index.delete_ids") as keywords:
            collection = client.return_value.get_collection.return_value
            collection.metadata = {"embedding_fingerprint": "fingerprint"}
            collection.get.return_value = {"ids": target + retained + [f"img-{sibling.pk}-pic", f"img-{removed.pk}-pic"]}
            with self.captureOnCommitCallbacks(execute=True):
                delete_documents(self.user, self.kb, [removed.pk])
        expected = {*target, f"img-{removed.pk}-pic"}
        self.assertEqual(set(collection.delete.call_args.kwargs["ids"]), expected)
        keywords.assert_called_once_with(kb.slug, expected)
        self.assertTrue(Path(sibling.file.path).exists())
        self.delete_source.assert_not_called()
        self.reset.assert_not_called()

    def test_unauthorized_unknown_or_foreign_id_rejects_entire_batch(self):
        other = get_user_model().objects.create_user("other", is_staff=True)
        unrelated = KnowledgeBase.objects.create(name="other", slug="other", visibility="individual",
                                                 created_by=self.user)
        first = self.doc(self.child("keep"))
        foreign = self.doc(unrelated)
        with self.assertRaises(Http404):
            delete_documents(other, self.kb, [first.pk])
        with self.assertRaises(Http404):
            delete_documents(self.user, self.kb, [first.pk, foreign.pk])
        with self.assertRaises(ValueError):
            delete_documents(self.user, self.kb, [first.pk, "oops"])
        self.assertEqual(Document.objects.count(), 2)
        self.assertTrue(Path(first.file.path).exists())

    def test_engine_documents_are_protected_even_if_mixed_with_uploads(self):
        regular = self.doc(self.child("manual"))
        source = self.doc(self.child("source"))
        feed = KnowledgeFeed.objects.create(kb=self.kb, created_by=self.user, name="engine")
        FeedRecord.objects.create(feed=feed, kb=source.kb, document=source, external_id="id")
        with self.assertRaisesMessage(ValueError, "数据源"):
            delete_documents(self.user, self.kb, [regular.pk, source.pk])
        self.assertEqual(Document.objects.count(), 2)

    def test_one_refresh_per_partial_group_and_none_for_full_removal(self):
        tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "摘要"}])
        group = TrackerItem.objects.create(tracker=tracker, name="Pump")
        row = TrackerRow.objects.create(item=group, tracker=tracker, values={"摘要": "A"}, status="done")
        first, second, last = (self.doc(self.child(slug), item=group) for slug in ("a", "b", "c"))
        with self.captureOnCommitCallbacks(execute=True):
            delete_documents(self.user, self.kb, [first.pk, second.pk])
        self.retry.assert_called_once_with(last.pk)
        row.refresh_from_db()
        self.assertEqual((row.status, row.values), ("pending", {}))
        other = self.doc(self.child("d"), item=group)
        with self.captureOnCommitCallbacks(execute=True):
            delete_documents(self.user, self.kb, [last.pk, other.pk])
        self.assertFalse(TrackerItem.objects.filter(pk=group.pk).exists())
        self.assertFalse(TrackerRow.objects.filter(pk=row.pk).exists())
        self.retry.assert_called_once()

    def test_sync_exclusion_requires_all_revisions_and_retains_remote_identity(self):
        item, old, staged = self.pair()
        with self.assertRaisesMessage(ValueError, "版本"):
            delete_documents(self.user, self.kb, [old.pk])
        self.assertEqual(Document.objects.count(), 2)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(delete_documents(self.user, self.kb, [old.pk, staged.pk]), 2)
        item.refresh_from_db()
        self.assertEqual((item.current_id, item.pending_id, item.paused, item.excluded_name),
                         (None, None, False, old.original_name))
        self.assertFalse(Document.objects.exists())
        self.assertFalse(self.kb.children.exists())
        self.assertFalse(Path(old.file.path).exists())
        self.assertFalse(Path(staged.file.path).exists())

    def test_outer_rollback_restores_both_sync_state_and_manual_records(self):
        item, old, staged = self.pair()
        plain = self.doc(self.child("plain"))
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(RuntimeError), transaction.atomic():
                delete_documents(self.user, self.kb, [plain.pk, old.pk, staged.pk])
                self.assertFalse(Document.objects.exists())
                raise RuntimeError("folder removal interrupted")
        self.reset.assert_not_called()
        self.delete_source.assert_not_called()
        self.assertEqual(Document.objects.count(), 3)
        self.assertTrue(all(Path(doc.file.path).exists() for doc in (plain, old, staged)))
        item.refresh_from_db()
        self.assertEqual((item.current_id, item.pending_id, item.excluded_name), (old.pk, staged.pk, ""))
