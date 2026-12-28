"""Integration tests for resumable record uploads through the document tab."""
import json
import os
import time
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from kb import record_uploads
from kb.models import Document, DocumentFolder, KbTracker, KnowledgeBase


class RecordTransferTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=self.root / "media", DATA_DIR=self.root / "data"))
        self.worker = self.enterContext(patch("kb.pipeline.process_document_async"))
        self.owner = get_user_model().objects.create_user("uploader")
        self.client.force_login(self.owner)
        self.kb = KnowledgeBase.objects.create(name="Reports", slug="record-transfer", is_folder=True,
                                               visibility="individual", created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True)
        self.url = reverse("kb:manage_detail", args=[self.kb.slug])
        self.options = {"tracker_upload_key": str(uuid4()), "record_mode": "group", "item_name": "Package 1"}

    def send(self, step, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, {**self.options, "record_transfer": step, **extra},
                                    HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def stage(self, position, *parts):
        return self.send("stage", position=position, part_sizes=json.dumps([size for _, _, size in parts]),
                         part=[SimpleUploadedFile(name, data) for name, data, _ in parts]).json()

    def folders(self):
        return [p for p in record_uploads._root().iterdir() if p.is_dir()]

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_resume_replay_and_commit_once_including_split_zip_and_spreadsheet(self):
        folder = DocumentFolder.objects.create(kb=self.kb, name="Inbox")
        package = BytesIO()
        with ZipFile(package, "w") as archive:
            archive.writestr("inside.txt", "source")
        raw = package.getvalue()
        part = ("图纸.pdf", b"1234", 7)
        first = self.stage("0:0", part)
        self.assertEqual(first, {"ok": True, "next_file": 0, "offset": 4})
        self.assertEqual(self.stage("0:0", part), first)
        self.assertEqual(self.send("status").json(), first)
        self.assertFalse(self.send("commit", file_count=1).json()["ok"])
        self.assertFalse(self.stage("0:4", ("different.pdf", b"567", 7))["ok"])
        self.assertEqual(self.stage("0:4", ("图纸.pdf", b"567", 7), ("docs.zip", raw[:9], len(raw))),
                         {"ok": True, "next_file": 1, "offset": 9})
        self.assertEqual(self.stage("1:9", ("docs.zip", raw[9:], len(raw)), ("parts.csv", b"x\n1", 3)),
                         {"ok": True, "next_file": 3, "offset": 0})
        self.assertFalse(self.send("commit", file_count=4).json()["ok"])
        self.assertFalse(self.tracker.items.exists())
        self.assertFalse(Document.objects.exists())
        self.worker.assert_not_called()
        options = dict(file_count=3, document_folder=folder.pk, spreadsheet_modes='["", "", "rows"]')
        result = self.send("commit", **options).json()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.send("status").json(), result)
        self.assertEqual(self.send("commit", **options).json(), result)
        self.assertEqual(self.stage("0:0", part), result)
        self.worker.assert_called_once()
        group = self.tracker.items.get()
        self.assertEqual(folder.placements.get().item_id, group.pk)
        self.assertEqual({d.original_name: Path(d.file.path).read_bytes() for d in group.documents.all()},
                         {"图纸.pdf": b"1234567", "inside.txt": b"source", "parts.csv": b"x\n1"})
        self.assertEqual(group.documents.get(original_name="parts.csv").spreadsheet_mode, "rows")
        self.assertEqual(self.folders(), [])
        self.assertContains(self.client.get(result["record_url"]), "Package 1")

    def test_failed_validation_and_revoked_permissions_cannot_publish_partial_record(self):
        self.stage("0:0", ("good.txt", b"a", 1), ("bad.exe", b"b", 1))
        self.assertFalse(self.send("commit", file_count=2).json()["ok"])
        self.assertFalse(self.kb.children.exists())
        self.assertFalse(self.tracker.items.exists())
        self.assertFalse(any(p.is_file() for p in (self.root / "media").rglob("*")))
        self.worker.assert_not_called()
        self.tracker.enabled = False
        self.tracker.save(update_fields=["enabled"])
        self.assertFalse(self.send("commit", file_count=2).json()["group_records"])
        self.assertFalse(self.kb.children.exists())

    def test_staging_is_scoped_and_cannot_be_retargeted(self):
        self.stage("0:0", ("original.txt", b"original", 8))
        self.assertFalse(self.send("status", item_name="New package").json()["ok"])
        other = get_user_model().objects.create_user("another")
        self.client.force_login(other)
        self.assertEqual(self.send("status").status_code, 404)
        self.kb.visibility = "shared"
        self.kb.save(update_fields=["visibility"])
        self.kb.contributors.add(self.owner, other)
        self.assertEqual(self.send("status").json()["next_file"], 0)
        self.assertFalse(self.send("commit", file_count=1).json()["ok"])
        self.client.force_login(self.owner)
        self.assertTrue(self.send("commit", file_count=1).json()["ok"])
        self.client.force_login(other)
        self.assertFalse(self.send("status").json()["ok"])

    def test_append_is_all_or_nothing_and_can_be_replayed(self):
        self.stage("0:0", ("a.txt", b"a", 1))
        self.send("commit", file_count=1)
        row = self.tracker.rows.get()
        self.options = {"tracker_upload_key": str(uuid4()), "record_mode": "append", "target_row": row.pk}
        self.stage("0:0", ("b.txt", b"b", 1), ("c.txt", b"c", 1))
        self.assertEqual(row.item.documents.count(), 1)
        a = self.send("commit", file_count=2).json()
        self.assertEqual(self.send("commit", file_count=2).json(), a)
        self.assertEqual(self.tracker.rows.get(), row)
        self.assertEqual(row.item.documents.count(), 3)
        self.assertFalse(self.send("status", target_row=row.pk + 1).json()["ok"])

    def test_expiry_ignores_active_uploads_and_does_not_touch_committed_documents(self):
        self.stage("0:0", ("a.txt", b"a", 1))
        self.send("commit", file_count=1)
        self.options["tracker_upload_key"] = str(uuid4())
        self.stage("0:0", ("b.txt", b"b", 1))
        folder, = self.folders()
        record_uploads.expire()
        self.assertTrue(folder.exists())
        old = time.time() - record_uploads.EXPIRES_AFTER - 10
        os.utime(folder, (old, old))
        with record_uploads._locked(folder) as acquired:
            self.assertTrue(acquired)
            record_uploads.expire()
            self.assertTrue(folder.exists())
        record_uploads.expire()
        self.assertFalse(folder.exists())
        self.assertEqual(self.send("status").json()["next_file"], 0)
        self.assertEqual(Path(Document.objects.get().file.path).read_bytes(), b"a")
