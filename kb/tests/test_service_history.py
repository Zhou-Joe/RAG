import json
import os
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from fos_rag import service_history as history
from kb import ingestion, tracker
from kb.models import Document, KbTracker, KnowledgeBase, TrackerItem, TrackerRow


class ServiceHistoryTests(TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, FOS_DATA_DIR=root, FOS_BOOT_ID=uuid4().hex))
        self.enterContext(patch.object(history, "_health_at", 0))
        self.enterContext(patch.object(history, "_finished", False))
        self.enterContext(patch.object(history, "_responded", threading.Event()))
        self.root = Path(root)

    def test_preserves_failed_start_and_distinguishes_missing_exit_from_cleanup(self):
        history.mark("finalize_restore")
        history.mark("migrate", code=1)
        os.environ["FOS_BOOT_ID"] = uuid4().hex
        history.mark("web")
        os.environ["FOS_BOOT_ID"] = uuid4().hex
        history.mark("web")
        history.mark(ending="cleanup")
        with patch.object(history, "_finished", False):
            os.environ["FOS_BOOT_ID"] = uuid4().hex
            history.mark("web")
            self.assertEqual(self.client.get("/health/").content, b"ok")
            history.mark()
        runs = history.history()
        self.assertEqual(len(runs), 4)
        self.assertTrue(runs[0]["current"])
        self.assertIsNotNone(runs[0]["health"])
        self.assertCountEqual([(run["result"], run["code"]) for run in runs[1:]], [
            ("启动失败", 1), ("未记录退出原因", None), ("已执行退出清理", None),
        ])

    def test_container_memory_counters_are_relative_to_start_and_not_assumed(self):
        group = self.root / "cgroup"
        group.mkdir()
        self.assertEqual(history._memory(group), {})
        (group / "memory.current").write_text("1024")
        (group / "memory.max").write_text("max")
        self.assertNotIn("limit", history._memory(group))
        (group / "memory.max").write_text("8589934592")
        (group / "memory.peak").write_text("1234567")
        (group / "memory.events").write_text("oom 5\noom_kill 3\n")
        with patch.object(history, "_memory", return_value=history._memory(group)):
            history.mark("web")
        (group / "memory.events").write_text("oom 6\noom_kill 4\n")
        with patch.object(history, "_memory", return_value=history._memory(group)):
            history.mark()
        row, = history.history()
        self.assertEqual((row["peak"], row["limit"], row["kills"]), (1234567, 8589934592, 1))

    def test_only_staff_can_see_allowlisted_data_and_local_dev_skips_recording(self):
        history.mark("web")
        path = history._record_path()
        path.write_text(json.dumps({**json.loads(path.read_text()), "token": "DO-NOT-EXPOSE"}))
        url = reverse("dashboard:index")
        reader = get_user_model().objects.create_user("reader")
        self.client.force_login(reader)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get("/health/queue/"), "service_starts")
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        response = self.client.get(url)
        self.assertContains(response, "服务启动记录")
        self.assertNotContains(response, "DO-NOT-EXPOSE")
        del os.environ["FOS_BOOT_ID"]
        self.assertNotContains(self.client.get(url), "服务启动记录")

    def test_corrupt_or_unwritable_diagnostics_do_not_block_startup_or_restore(self):
        with patch.object(Path, "mkdir", side_effect=PermissionError), patch("sys.stderr"):
            history.mark("finalize_restore")
        self.assertEqual(history.history(), [])
        history.mark("web")
        history._record_path().write_text("broken")
        self.assertEqual(history.history(), [])
        history.mark("web")
        history.mark(ending="restore")
        history.mark(ending="cleanup")
        del os.environ["FOS_BOOT_ID"]
        os.environ["FOS_BOOT_ID"] = uuid4().hex
        self.assertEqual(history.history()[0]["result"], "恢复数据后重启")

    def test_retention_does_not_touch_other_files(self):
        for _ in range(history.KEEP + 2):
            os.environ["FOS_BOOT_ID"] = uuid4().hex
            history.mark("finalize_restore")
            (history._folder() / "other.json").write_text("keep")
        self.assertEqual(len(list(history._files(history._folder()))), history.KEEP)
        self.assertEqual((history._folder() / "other.json").read_text(), "keep")


class RestartRecoveryTests(TransactionTestCase):
    def setUp(self):
        self.kb = KnowledgeBase.objects.create(slug="restart", name="Restart")
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Code"}])

    def test_recovery_bounds_threads_and_skips_deleted_or_already_completed_rows(self):
        docs = Document.objects.bulk_create([
            Document(kb=self.kb, original_name=f"{i}.txt", status="completed") for i in range(94)
        ])
        rows = TrackerRow.objects.bulk_create([TrackerRow(tracker=self.tracker, document=d) for d in docs])
        rows[-1].delete()
        TrackerRow.objects.filter(pk=rows[-2].pk).update(status="done")
        release = threading.Event()
        two_started = threading.Event()
        called = []

        def run(pk, tracker_id):
            called.append((pk, tracker_id))
            if len(called) >= 2:
                two_started.set()
            release.wait(5)
            if pk == docs[0].pk:
                raise ValueError("one broken input")

        jobs = [(doc.pk, self.tracker.pk) for doc in docs]
        with patch.object(tracker, "run_extraction", side_effect=run), patch.object(ingestion.logger, "exception") as log:
            workers = ingestion._resume_extractions(jobs)
            try:
                self.assertTrue(two_started.wait(5))
                self.assertEqual((len(workers), len(called)), (2, 2))
            finally:
                release.set()
                for worker in workers:
                    worker.join(10)
                    self.assertFalse(worker.is_alive())
        log.assert_called_once()
        self.assertCountEqual(called, jobs[:92])

    def test_single_group_and_split_report_survive_second_restart_without_replaying_done(self):
        group = TrackerItem.objects.create(tracker=self.tracker, name="Batch")
        doc = Document.objects.create(kb=self.kb, original_name="file.txt", status="completed")
        member = Document.objects.create(kb=self.kb, original_name="part.txt", status="completed", tracker_item=group)
        reports = Document.objects.create(kb=self.kb, original_name="reports.pdf", status="completed",
                                          split_pdf_reports=True)
        TrackerRow.objects.create(tracker=self.tracker, item=group)
        TrackerRow.objects.create(tracker=self.tracker, document=doc, status="failed",
                                  error=tracker.SERVICE_ERROR + "unavailable")
        for n in (1, 2):
            TrackerRow.objects.create(tracker=self.tracker, document=reports, report_number=n)
        with patch.object(ingestion, "_resume_extractions") as start:
            ingestion._recover_logged()
            ingestion._recover_logged()
            self.assertEqual(start.call_count, 2)
            for call in start.call_args_list:
                self.assertCountEqual(call.args[0], [(doc.pk, self.tracker.pk), (member.pk, None),
                                                     (reports.pk, self.tracker.pk)])
            self.tracker.rows.update(status="done")
            ingestion._recover_logged()
            self.assertEqual(start.call_count, 2)
