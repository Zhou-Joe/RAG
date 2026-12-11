from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.db import OperationalError
from django.test import TestCase, override_settings

from kb.models import Document, KnowledgeBase
from kb.views import _create_manual_document


class DocumentStorageNameTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=self.root, DATA_DIR=self.root))
        self.user = get_user_model().objects.create_user("storage-owner")
        self.kb = KnowledgeBase.objects.create(name="Manuals", slug="manuals", is_folder=True,
                                               visibility="individual", created_by=self.user)

    def test_multidot_upload_keeps_display_name_and_uses_short_storage_path(self):
        name = "28_25_00.01USER" + ".revision" * 15 + ".DOCX"
        doc = _create_manual_document(self.kb, SimpleUploadedFile(name, b"manual"), self.user)
        doc.refresh_from_db()
        self.assertEqual(doc.original_name, name)
        self.assertEqual(doc.file_type, "docx")
        self.assertEqual(doc.file.name, f"documents/{doc.pk.hex}.docx")
        self.assertEqual(Path(doc.file.path).read_bytes(), b"manual")

    def test_overlong_display_name_keeps_final_extension(self):
        # ContentFile avoids UploadedFile's own 255-character filename truncation.
        name = "技术说明." * 60 + "final.pdf"
        doc = _create_manual_document(self.kb, ContentFile(b"pdf", name=name), self.user)
        doc.refresh_from_db()
        self.assertEqual(doc.original_name, name[:251] + ".pdf")
        self.assertEqual(doc.file.name, f"documents/{doc.pk.hex}.pdf")

    def test_sync_preserves_revision_directory_and_only_displays_basename(self):
        revision = uuid4().hex
        name = "28_25_00.01USER" + ".revision" * 15 + ".docx"
        upload = ContentFile(b"synced", name=f"sharepoint/{revision}/{name}")
        doc = _create_manual_document(self.kb, upload, self.user, child_slug=f"spfile-{revision}")
        doc.refresh_from_db()
        self.assertEqual(doc.original_name, name)
        self.assertEqual(doc.file.name, f"documents/sharepoint/{revision}/{doc.pk.hex[:12]}.docx")
        self.assertEqual(Path(doc.file.path).read_bytes(), b"synced")

    def test_manual_upload_cannot_select_a_sync_directory(self):
        upload = ContentFile(b"manual", name=f"sharepoint/{uuid4().hex}/report.pdf")
        doc = _create_manual_document(self.kb, upload, self.user)
        self.assertEqual(doc.file.name, f"documents/{doc.pk.hex}.pdf")
        self.assertEqual(doc.original_name, "report.pdf")

    def test_document_save_failure_removes_stored_file_and_new_child(self):
        def fail_save(doc, *args, **kwargs):
            self.assertEqual(Path(doc.file.path).read_bytes(), b"manual")
            raise RuntimeError("document insert failed")

        with patch.object(Document, "save", autospec=True, side_effect=fail_save):
            with self.assertRaisesRegex(RuntimeError, "document insert failed"):
                _create_manual_document(self.kb, SimpleUploadedFile("manual.txt", b"manual"), self.user)
        self.assertFalse(any(path.is_file() for path in self.root.rglob("*")))
        self.assertFalse(KnowledgeBase.objects.filter(parent=self.kb).exists())

    @patch("kb.db_retry.time.sleep")
    def test_database_lock_retry_can_still_read_temporary_upload(self, sleep):
        body = b"large upload"
        upload = self.enterContext(TemporaryUploadedFile("manual.pdf", "application/pdf", len(body), "utf-8"))
        upload.write(body)
        upload.seek(0)
        save = Document.save
        attempts = []

        def retry_once(doc, *args, **kwargs):
            attempts.append(doc.file.name)
            if len(attempts) == 1:
                raise OperationalError("database is locked")
            return save(doc, *args, **kwargs)

        with patch.object(Document, "save", autospec=True, side_effect=retry_once):
            doc = _create_manual_document(self.kb, upload, self.user)
        sleep.assert_called_once()
        self.assertEqual(len(attempts), 2)
        self.assertEqual(Path(doc.file.path).read_bytes(), body)
        stored = [path for path in (self.root / "documents").rglob("*") if path.is_file()]
        self.assertEqual(stored, [Path(doc.file.path)])
        self.assertEqual(KnowledgeBase.objects.filter(parent=self.kb).count(), 1)
