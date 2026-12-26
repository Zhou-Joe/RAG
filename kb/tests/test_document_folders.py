from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from kb.models import (Document, DocumentFolder, DocumentPlacement, FeedRecord, KbTracker, KnowledgeBase,
                       KnowledgeFeed, SharePointFile, SharePointSource, TrackerItem, TrackerRow)


class DocumentFolderTests(TestCase):
    def setUp(self):
        media = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=media))
        self.enterContext(patch("kb.pipeline.process_document_async"))
        self.owner = get_user_model().objects.create_user("organizer", is_staff=True)
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="Ops", slug="ops", is_folder=True, created_by=self.owner)
        self.manage = reverse("kb:manage_detail", args=[self.kb.slug])
        self.url = reverse("kb:document_folders", args=[self.kb.slug])
        self.status = reverse("kb:doc_status", args=[self.kb.slug])
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "名称"}])
        self.a = self.folder("项目 A")
        self.b = self.folder("图纸", self.a)

    def request(self, action, **params):
        return self.client.post(self.url, {"action": action, **params}, content_type="application/json")

    def command(self, action, **params):
        response = self.request(action, **params)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def folder(self, name, parent=""):
        return self.command("create", name=name, destination=parent)["folder"]

    def doc(self, name, **kwargs):
        child = KnowledgeBase.objects.create(name=name, slug=name, parent=self.kb, created_by=self.owner)
        return Document.objects.create(kb=child, original_name=name + ".txt", file_type="txt",
                                       status="completed", **kwargs)

    def upload(self, names, **fields):
        return self.client.post(self.manage, {"file": [SimpleUploadedFile(n + ".txt", b"source") for n in names],
                                              **fields}, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()

    def test_scope_duplicate_names_cycle_and_atomic_move(self):
        other = KnowledgeBase.objects.create(name="Other", slug="other", created_by=self.owner)
        foreign = str(DocumentFolder.objects.create(kb=other, name="Other").pk)
        outside = Document.objects.create(kb=other, original_name="other.txt")
        doc = self.doc("keep")
        for name in ("", " . ", "..", "a/b", "a\\b", "a\nb", "a" * 161, "项目 a"):
            self.assertEqual(self.request("create", name=name).status_code, 409)
        for dest in (self.b, self.a, foreign):
            res = self.request("move", folders=[self.a], entries=[str(doc.pk)], destination=dest)
            self.assertEqual(res.status_code, 409)
        self.assertEqual(self.request("move", entries=[str(doc.pk), str(outside.pk)], destination=self.a).status_code, 409)
        self.assertEqual(self.request("create", destination=foreign, name="escape").status_code, 409)
        same = self.folder("图纸")
        self.assertEqual(self.request("move", folders=[same], entries=[str(doc.pk)],
                                      destination=self.a).status_code, 409)
        self.assertFalse(DocumentPlacement.objects.exists())
        self.assertIsNone(DocumentFolder.objects.get(pk=self.a).parent_id)
        self.assertEqual(self.request("preview_delete", folders=[foreign]).status_code, 409)
        self.client.force_login(get_user_model().objects.create_user("readonly"))
        for command in ("create", "rename", "move", "preview_delete", "delete"):
            self.assertEqual(self.request(command, folders=[self.a], name="no").status_code, 403)

    def test_group_upload_stays_together_when_appended_and_moved(self):
        group = self.upload(["spec", "certificate"], record_mode="group", item_name="供应商资料",
                            tracker_upload_key=str(uuid4()), document_folder=self.b)
        self.assertTrue(group["ok"], group)
        key = "record-" + str(group["item_id"])
        item = TrackerItem.objects.get(pk=group["item_id"])
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"], {key: self.b})
        before = self.client.get(self.status, {"listing": "1"}).json()
        self.command("move", entries=[key], destination=self.a)
        poll = self.client.get(self.status, {"listing": "1", "cursor": before["cursor"]}).json()
        self.assertTrue(poll["incremental"])
        self.assertEqual(poll["filing"]["placements"], {key: self.a})
        self.assertEqual(poll["rows_html"], "")
        item.documents.update(status="completed")
        added = self.upload(["new"], record_mode="append", target_document=str(item.documents.first().pk),
                            tracker_upload_key=str(uuid4()), document_folder=self.b)
        self.assertTrue(added["ok"], added)
        self.assertEqual(item.documents.count(), 3)
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"], {key: self.a})
        self.assertEqual(self.command("move", entries=[key], destination="")["filing"]["placements"], {})
        self.assertEqual(TrackerRow.objects.get().item, item)

    def test_upload_to_current_directory_and_convert_singleton_to_record(self):
        doc = self.upload(["original"], document_folder=self.b)
        self.assertTrue(doc["ok"])
        Document.objects.filter(pk=doc["doc_id"]).update(status="completed")
        self.assertFalse(self.upload(["wrong"], document_folder=str(uuid4()))["ok"])
        self.assertEqual(Document.objects.count(), 1)
        self.assertEqual(self.kb.children.count(), 1)
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"], {doc["doc_id"]: self.b})
        result = self.upload(["new"], record_mode="append", target_document=doc["doc_id"], tracker_upload_key=str(uuid4()))
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"],
                         {"record-" + str(result["item_id"]): self.b})

    def test_delete_snapshot_rejects_additions_and_tampering(self):
        item = self.tracker.items.create(name="合同")
        first, second = [self.doc(s, tracker_item=item) for s in ("contract", "quote")]
        key = "record-" + str(item.pk)
        self.command("move", entries=[key], destination=self.b)
        preview = self.command("preview_delete", folders=[self.a, self.b], entries=[key])
        self.assertEqual((preview["folder_count"], preview["document_count"]), (2, 2))
        self.assertEqual(self.request("delete", folders=[self.a], token="bad").status_code, 409)
        self.assertEqual(self.request("delete", entries=[str(uuid4())], token=preview["token"]).status_code, 409)
        third = self.doc("appended", tracker_item=item)
        self.assertEqual(self.request("delete", folders=[self.a], token=preview["token"]).status_code, 409)
        self.assertEqual(Document.objects.count(), 3)
        self.assertEqual(DocumentFolder.objects.count(), 2)
        selected = [str(first.pk), str(third.pk)]
        partial = self.command("preview_delete", documents=selected)
        self.assertEqual(partial["document_count"], 2)
        deleted = self.command("delete", documents=selected, token=partial["token"])
        self.assertEqual(deleted["filing"]["placements"], {str(second.pk): self.b})
        self.assertEqual(Document.objects.get(), second)
        self.assertEqual(DocumentFolder.objects.count(), 2)

    def test_append_to_synced_file_transfers_placement_to_group(self):
        provider = SharePointSource.objects.create(kb=self.kb, provider="local")
        doc = self.doc("local")
        SharePointFile.objects.create(source=provider, current=doc, remote_id="local")
        self.command("move", entries=[str(doc.pk)], destination=self.a)
        group = self.upload(["appendix"], record_mode="append", target_document=str(doc.pk),
                            tracker_upload_key=str(uuid4()))
        self.assertTrue(group["ok"], group)
        key = "record-" + str(group["item_id"])
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"], {key: self.a})
        self.assertEqual(self.command("move", entries=[key], destination="")["filing"]["placements"], {})
        self.assertFalse(DocumentPlacement.objects.exists())

    def test_synced_replacement_and_feed_protection(self):
        self.kb.purpose = KnowledgeBase.Purpose.SHAREPOINT
        self.kb.save()
        provider = SharePointSource.objects.create(kb=self.kb, provider="local")
        doc = self.doc("remote")
        file = SharePointFile.objects.create(source=provider, current=doc, remote_id="remote")
        self.command("move", entries=[str(doc.pk)], destination=self.a)
        replacement = self.doc("replacement")
        file.current = replacement
        file.save()
        doc.delete()
        self.assertEqual(self.client.get(self.manage).context["filing"]["placements"], {str(replacement.pk): self.a})
        feed = KnowledgeFeed.objects.create(kb=self.kb, name=self.kb.name, adapter_spec={"ingest_mode": "documents"})
        managed = self.doc("managed")
        FeedRecord.objects.create(feed=feed, external_id="managed", document=managed, kb=managed.kb)
        self.command("move", entries=[str(managed.pk)], destination=self.b)
        self.assertEqual(self.request("preview_delete", folders=[self.a]).status_code, 409)
        self.assertEqual(Document.objects.count(), 2)
        self.command("move", entries=[str(managed.pk)], destination="")
        preview = self.command("preview_delete", folders=[self.a])
        self.assertEqual(preview["synced_count"], 1)
        self.command("delete", folders=[self.a], token=preview["token"])
        file.refresh_from_db()
        self.assertTrue(file.excluded_name)
        self.assertEqual(Document.objects.get(), managed)
