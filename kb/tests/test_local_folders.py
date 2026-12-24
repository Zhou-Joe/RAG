import json
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import sharepoint_sync
from kb.models import Document, KnowledgeBase, SharePointSource


class LocalFolderTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=base / "media", DATA_DIR=base,
                                           CHROMA_ROOT=base / "chroma", MD_ROOT=base / "md"))
        self.enterContext(patch("kb.pipeline.process_document_async"))
        self.wake = self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.enterContext(patch("kb.retriever.reset_kb_collection"))
        self.enterContext(patch("kb.keyword_index.delete_kb"))
        self.enterContext(patch("kb.document_outline.discard_index"))
        self.user = get_user_model().objects.create_user("folder-owner")
        self.client.force_login(self.user)
        self.binding = str(uuid.uuid4())
        self.create = {"name": "Docs", "purpose": "local", "local_folder": "资料",
                       "local_binding": self.binding, "sp_start": "on"}
        self.ajax = {"HTTP_X_REQUESTED_WITH":"XMLHttpRequest"}
        response = self.client.post(reverse("kb:manage_list"), self.create, **self.ajax)
        self.assertTrue(response.json()["ok"], response.content)
        self.source = SharePointSource.objects.get(pk=response.json()["local_source"])
        self.settings_url = response.json()["url"]
        self.entry = {"path":"A/report.txt", "modified":123456, "size":3}

    def post(self, action, **data):
        return self.client.post(reverse("kb:local_folder_sync"), {
            "action":action, "source":self.source.pk, "binding":self.binding, **data}, **self.ajax)

    def begin(self):
        response = self.post("begin").json()
        self.assertTrue(response["run"])
        return response["run"]

    def plan(self, run, *entries):
        return self.post("plan", run=run, files=json.dumps(entries)).json()["needed"]

    def upload(self, run, entry, raw=b"old"):
        return self.post("upload", run=run, entry=json.dumps(entry),
                         file=SimpleUploadedFile(entry["path"].split("/")[-1], raw))

    def test_private_browser_source_never_claimed_by_server_workers(self):
        self.assertEqual((self.source.provider, self.source.interval_minutes, self.source.kb.visibility),
                         ("local", 5, "individual"))
        self.assertNotIn(self.binding, self.source.connection)
        self.assertEqual(sharepoint_sync.run_due(), [])
        self.assertIsNone(sharepoint_sync.execute(self.source.pk))
        self.wake.assert_not_called()
        page = self.client.get(self.settings_url)
        self.assertContains(page, "资料")
        self.assertNotContains(page, self.binding)
        self.assertNotContains(page, "sp_list_url")
        self.assertContains(self.client.get(reverse("kb:manage_list")), 'data-origin="local"')
        detail = self.client.get(reverse("kb:manage_detail", args=[self.source.kb.slug]))
        self.assertContains(detail, '<span class="kb-purpose-badge">本机文件夹</span>')
        for name in ("", "../work", r"C:\private", "/etc", ".", "a/b"):
            result = self.client.post(reverse("kb:manage_list"), {**self.create, "local_folder":name}, **self.ajax)
            self.assertEqual(result.status_code, 400)
        self.assertEqual(KnowledgeBase.objects.count(), 1)

    def test_incremental_scan_separate_relative_paths_and_retained_copies(self):
        run = self.begin()
        self.assertIsNone(self.post("begin").json()["run"])
        second = {**self.entry, "path":"B/report.txt"}
        self.assertEqual(self.plan(run, self.entry, second, dict(second, path="app.exe")), [0,1])
        for entry in (self.entry, second):
            self.assertEqual(self.upload(run, entry).json()["outcome"], "created")
        self.assertEqual(self.plan(run, self.entry, second), [])
        self.assertEqual(self.upload(run, second).json()["outcome"], "unchanged")
        self.assertEqual(self.source.files.count(), 2)
        for item in self.source.files.all():
            Document.objects.filter(pk=item.pending_id).update(status="completed")
            sharepoint_sync.publish(item.pending)
        counts = self.post("finish", run=run).json()["counts"]
        self.assertEqual((counts["created"], counts["skipped"]), (2,1))
        self.assertIsNone(self.post("begin").json()["run"])
        self.client.post(self.settings_url, {"action":"sync"}, **self.ajax)
        run = self.begin()
        changed = {**self.entry, "modified":123457}
        self.assertEqual(self.plan(run, second, changed), [1])
        self.assertEqual(self.upload(run, changed, b"new").json()["outcome"], "updated")
        item = self.source.files.get(pending__isnull=False)
        self.assertEqual(item.current.file.read(), b"old")
        self.assertEqual(item.pending.file.read(), b"new")
        Document.objects.filter(pk=item.pending_id).update(status="completed")
        sharepoint_sync.publish(item.pending)
        self.post("finish", run=run)
        self.assertEqual(Document.objects.count(), 2)
        SharePointSource.objects.update(next_run_at=timezone.now())
        self.post("finish", run=self.begin())  # The browser directory is now empty.
        self.assertEqual(Document.objects.count(), 2)
        self.wake.assert_not_called()

    def test_invalid_paths_types_and_stale_owners_cannot_upload(self):
        run = self.begin()
        for path in ("../secret.txt", "a/../b.txt", "/x.txt", ".env.txt", "file.exe", r"C:\app.txt", "x//y.txt"):
            self.assertEqual(self.upload(run, dict(self.entry, path=path)).status_code, 400)
        self.assertEqual(self.upload(run, self.entry, b"too long").status_code, 400)
        self.assertEqual(self.post("begin", account="different").status_code, 403)
        self.assertEqual(self.post("begin", binding=str(uuid.uuid4())).status_code, 409)
        self.client.force_login(get_user_model().objects.create_user("other", is_staff=True))
        self.assertEqual(self.post("begin").status_code, 404)
        self.assertEqual(self.upload(run, self.entry).status_code, 404)
        self.assertEqual(self.post("connect", folder="资料").status_code, 404)
        self.assertFalse(Document.objects.exists())

    def test_settings_and_paused_manual_sync_do_not_enable_server_polling(self):
        saved = self.client.post(self.settings_url, {"action":"save", "sp_interval":"1",
                                 "sp_provider":"sharepoint", "sp_mirror":"on"}, **self.ajax)
        self.assertTrue(saved.json()["ok"])
        self.source.refresh_from_db()
        self.assertEqual((self.source.interval_minutes, self.source.enabled, self.source.provider,
                          self.source.mirror_deletes), (1, False, "local", False))
        self.client.post(self.settings_url, {"action":"sync"}, **self.ajax)
        run = self.begin()
        invalid = self.upload(run, dict(self.entry, path="bad.pdf"))
        self.assertEqual(invalid.json()["outcome"], "failed")
        self.assertEqual(self.post("finish", run=run).json()["counts"]["failed"], 1)
        self.assertIsNone(self.post("begin").json()["run"])
        self.assertFalse(Document.objects.exists())
        self.wake.assert_not_called()

    def test_pause_interrupt_resume_and_switch_browser(self):
        run = self.begin()
        self.assertTrue(self.client.post(self.settings_url, {"action":"pause"}, **self.ajax).json()["ok"])
        self.assertIsNone(self.post("begin").json()["run"])
        self.assertNotEqual(self.upload(run, self.entry).status_code, 200)
        self.assertTrue(self.client.post(self.settings_url, {"action":"resume"}, **self.ajax).json()["ok"])
        run = self.begin()
        self.assertEqual(self.post("interrupt", run=run).status_code, 200)
        new = str(uuid.uuid4())
        self.assertEqual(self.post("connect", folder="other", binding=new).status_code, 400)
        self.assertTrue(self.post("connect", folder="资料", binding=new).json()["ok"])
        self.assertEqual(self.post("begin").status_code, 409)
        self.binding = new
        self.assertNotEqual(run, self.begin())
        self.assertFalse(Document.objects.exists())
        self.wake.assert_not_called()
