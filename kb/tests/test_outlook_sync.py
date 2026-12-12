"""Exercise personal Entra, the flow contract and normal KB document publication."""
from datetime import datetime, timedelta, timezone as utc
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from kb import sharepoint_sync as sync
from kb.feed_http import ResponseInterrupted, ResponseLimitExceeded, TransferDeadlineExceeded, read_url
from kb.models import Document, KbTracker, KnowledgeBase, SharePointSource, TrackerItem, TrackerRow
from kb.outlook_client import OutlookClient
from kb.sharepoint_client import FolderError, SlowDownload, unpack
from kb.sharepoint_entra import save_profile
from kb.tests.test_outlook_messages import attachment, message
from kb.tests.test_sharepoint_sync import LIST, reply


TOKEN = reply({"access_token": "fixture-token"})


class SearchWindows(SimpleTestCase):
    def setUp(self):
        self.end = datetime(2026, 11, 20, 8, tzinfo=utc.utc)
        self.config = {"list_url": LIST, "layout": "single", "tenant_id": str(uuid4()),
                       "client_id": str(uuid4()), "secret": "fixture",
                       "outlook": {"mode": "both", "sender": "", "subject": "", "days": 2}}

    def scan(self, *responses):
        client = OutlookClient(self.config, "application")
        with patch("kb.sharepoint_client.read_url", side_effect=[TOKEN, *responses]) as http:
            files = [f for batch in client.batches(self.end, False, lambda: None) for f in batch.values()]
        self.assertTrue(all(c.args[0] == LIST for c in http.call_args_list[1:]))
        return files, [c.kwargs["json_body"] for c in http.call_args_list[1:]]

    def test_splits_partial_ranges_and_never_follows_workflow_links(self):
        partial = reply({"value": [], "@odata.nextLink": "https://invalid.example/mail"})
        first = reply({"value": [message()]})
        for incomplete in (partial, reply(b"", status=413), ResponseLimitExceeded(), TransferDeadlineExceeded(),
                           ResponseInterrupted("ReadTimeout"), reply(b"", status=504),
                           reply({"value": [message()] * 1000})):
            files, calls = self.scan(incomplete, first, first)
            self.assertEqual(len(files), 2)
            self.assertEqual([p["searchQuery"] for p in calls], [
                "received>=11/18/2026 AND received<=11/20/2026", "received>=11/18/2026 AND received<=11/19/2026",
                "received:11/20/2026"])
        with self.assertRaises(FolderError):
            self.scan(*[partial] * 20)

    def test_slow_stream_keeps_the_lease_and_idle_timeout(self):
        from unittest.mock import Mock

        beat = Mock()
        client = OutlookClient(self.config, "application")
        empty = reply({"value": []})
        with patch("kb.sharepoint_client.read_url", side_effect=[TOKEN, TransferDeadlineExceeded(), empty, empty]) as send:
            list(client.batches(self.end, False, beat))
        calls = send.call_args_list[1:]
        self.assertEqual([c.kwargs["total_seconds"] for c in calls], [180, 180, 900])
        for c in calls:
            self.assertIs(c.kwargs["checkpoint"], beat)
            self.assertEqual(c.kwargs["timeout_seconds"], 110)
            self.assertNotIn("size<", c.kwargs["json_body"]["searchQuery"])
        self.config["outlook_since"] = (self.end - timedelta(minutes=10)).isoformat()
        with self.assertRaises(SlowDownload):
            self.scan(*[TransferDeadlineExceeded()] * 15)
        with self.assertRaisesRegex(FolderError, "lease"):
            self.scan(FolderError("lost lease"))

    def test_one_day_splits_without_gaps_or_excluding_large_messages(self):
        self.config["outlook_since"] = (self.end - timedelta(minutes=10)).isoformat()
        small = message(receivedDateTime="2026-11-20T07:30:00Z")
        large = {**small, "internetMessageId": "other", "id": "other"}
        files, calls = self.scan(ResponseLimitExceeded(), reply({"value": [small]}), ResponseInterrupted("ReadError"),
                                 reply({"value": []}), reply({"value": [large]}))
        self.assertEqual(len(files), 4)
        self.assertEqual([c["searchQuery"] for c in calls], [
            "received:11/20/2026", "received:11/20/2026 AND size<65536",
            "received:11/20/2026 AND size>=65536",
            "received:11/20/2026 AND size>=65536 AND size<262144",
            "received:11/20/2026 AND size>=262144"])
        self.assertTrue(all(c["includeAttachments"] and c["top"] == 25 for c in calls))

    def test_announced_oversize_is_rejected_before_transfer(self):
        with patch("kb.feed_http.resolve_target", return_value=("example.com", "203.0.113.1")), \
                patch("kb.feed_http.httpx.Client") as http:
            response = http.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
            response.headers = {"content-length": "66559043"}
            response.status_code = 200
            with self.assertRaises(ResponseLimitExceeded):
                read_url(LIST, limit=1024 * 1024)
            response.iter_raw.assert_not_called()

    def test_stream_budget_and_renewal_are_independent_of_idle_timeout(self):
        from unittest.mock import Mock

        beat = Mock()
        with patch("kb.feed_http.resolve_target", return_value=("example.com", "203.0.113.1")), \
                patch("kb.feed_http.httpx.Client") as http, patch("kb.feed_http.time") as clock:
            response = http.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
            response.headers = {}
            response.status_code = 200
            response.iter_raw.return_value = [b"ab", b"cd"]
            clock.monotonic.side_effect = [0, 80, 130]
            opts = dict(timeout_seconds=110, total_seconds=180, checkpoint=beat)
            self.assertEqual(read_url(LIST, **opts)[2], b"abcd")
            self.assertEqual(beat.call_count, 2)
            clock.monotonic.side_effect = [0, 80, 181]
            with self.assertRaises(TransferDeadlineExceeded):
                read_url(LIST, **opts)
            clock.monotonic.side_effect = [0, 80, 130]
            with self.assertRaises(ResponseLimitExceeded):
                read_url(LIST, limit=3, **opts)
            clock.monotonic.side_effect = [0, 80, 130]
            with self.assertRaises(TransferDeadlineExceeded):
                read_url(LIST, timeout_seconds=110)

    def test_filters_exact_utc_window_and_request_contract(self):
        self.config["outlook"].update(mode="body", sender="@example.org", subject="INSPECTION")
        files, calls = self.scan(reply([message(), message(id="bad", internetMessageId="other", subject="No"),
                                        message(internetMessageId="new", receivedDateTime="2026-11-20T08:00:01Z"),
                                        message(internetMessageId="earlier", receivedDateTime="2026-11-18T07:59:59Z"),
                                        message(internetMessageId="outsider", **{"from":"a@sub.example.org"})]))
        self.assertEqual(len(files), 1)
        self.assertEqual(calls, [{"searchQuery": "received>=11/18/2026 AND received<=11/20/2026",
                                  "top": 1000, "includeAttachments": False}])
        self.config["outlook_since"] = (self.end - timedelta(minutes=15)).isoformat()
        files, calls = self.scan(reply([message()]))
        self.assertEqual(files, [])
        self.assertEqual(calls[0]["searchQuery"], "received:11/20/2026")

    def test_incomplete_workflow_response_is_not_an_empty_mailbox(self):
        for body in ({"body": {"value": []}}, {"error": "secret"}, {"value": "invalid"}, [{"Id": "file"}]):
            with self.assertRaises(FolderError):
                self.scan(reply(body))


class MailSyncTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(DATA_DIR=root, MEDIA_ROOT=root / "media", MD_ROOT=root / "md",
                                            CHROMA_ROOT=root / "chroma"))
        self.owner = get_user_model().objects.create_user("mail-owner")
        self.client.force_login(self.owner)
        save_profile(self.owner, str(uuid4()), str(uuid4()), "application-secret")
        self.wake = self.enterContext(patch("kb.sharepoint_sync.wake"))
        self.queue = self.enterContext(patch("kb.pipeline.process_document_async"))
        self.form = {"action": "create_kb", "purpose": "outlook", "name": "Tender mail", "sp_list_url": LIST,
                     "sp_interval": "5", "sp_start": "on", "ol_mode": "both", "ol_days": "30",
                     "ol_sender": "@example.org", "ol_subject": "inspection"}
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def create(self):
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(reverse("kb:manage_list"), self.form, **self.ajax)
        self.assertEqual(result.status_code, 200, result.content)
        self.source = SharePointSource.objects.get()
        self.wake.assert_called_once_with(self.source.pk)
        self.settings = reverse("kb:sharepoint_settings", args=[self.source.kb.slug])
        self.item = message(receivedDateTime=(timezone.now() - timedelta(minutes=1)).isoformat())

    def scan(self, rows):
        SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
        with patch("kb.sharepoint_client.read_url", side_effect=[TOKEN, reply({"value": rows})]) as http, \
                self.captureOnCommitCallbacks(execute=True):
            run, = sync.run_due()
        self.assertEqual(http.call_count, 2)
        self.assertEqual(http.call_args.kwargs["headers"], {"Authorization": "Bearer fixture-token"})
        self.assertNotIn("application-secret", str(http.call_args))
        self.source.refresh_from_db()
        return run

    def test_private_profile_mail_ingestion_publishes_once_and_never_mirrors(self):
        self.form["sp_mirror"] = "on"
        self.create()
        self.assertEqual(self.source.kb.visibility, "individual")
        self.assertEqual(self.source.provider, "outlook")
        self.assertFalse(self.source.mirror_deletes)
        self.assertEqual(self.source.interval_minutes, 5)
        self.assertNotIn("example.org", self.source.connection)
        run = self.scan([self.item, self.item])
        self.assertEqual(run.status, "done", run.error)
        self.assertEqual((run.counts["created"], run.counts["messages"]), (2, 1))
        self.assertEqual(self.queue.call_count, 2)
        self.assertIn("outlook_since", unpack(self.source))
        self.assertNotIn("secret", unpack(self.source))
        body = Document.objects.get(file_type="txt")
        from kb.pipeline import _process_document
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.document_outline.document_index"), \
                patch("kb.descriptions.enqueue_import"), patch("kb.tracker.run_extraction_async"), \
                self.captureOnCommitCallbacks(execute=True):
            _process_document(str(body.pk))
        body.refresh_from_db()
        self.assertEqual(body.status, "completed", body.error_msg)
        self.assertIn("records", body.md_content)
        self.assertTrue(self.source.files.filter(current=body).exists())
        self.assertEqual(self.scan([self.item]).counts["unchanged"], 2)
        self.assertEqual(self.scan([]).counts["removed"], 0)
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(self.queue.call_count, 2)

    def test_thread_survives_polls_and_replies_and_reuses_approved_row(self):
        from kb.tracker import run_extraction

        self.create()
        tracker = self.source.kb.tracker
        self.assertTrue(tracker.enabled)
        first = {**self.item, "conversationId": "A-mail-thread"}
        reply_mail = {**first, "internetMessageId": "<reply@example.org>",
                      "subject": "Re: Inspection result", "body": "Follow-up", "attachments": [attachment(id="2")]}
        self.assertEqual(self.scan([first]).counts["created"], 2)
        row = tracker.rows.get()
        self.assertEqual(row.item.documents.count(), 2)
        self.assertEqual(row.item.name, first["subject"])
        self.assertNotIn("A-mail-thread", row.item.outlook_key)
        body = row.item.documents.get(file_type="txt")
        Document.objects.filter(pk=body.pk).update(status="completed", md_content="Inspection")
        self.assertFalse(run_extraction(body.pk))
        Document.objects.filter(file_type="pdf").update(status="completed", md_content="Initial PDF")
        self.assertTrue(run_extraction(body.pk))
        row.refresh_from_db()
        tracker.fields = [{"label": "Status"}]
        tracker.schema_version = 1
        tracker.save()
        row.values = {"Status": "Accepted"}
        row.field_sources = {"Status": None}
        row.save()
        stamp = row.updated_at
        self.assertEqual(self.scan([first]).counts["unchanged"], 2)
        row.refresh_from_db()
        self.assertEqual(row.updated_at, stamp)
        self.assertEqual(row.status, "done")
        self.assertEqual(self.scan([reply_mail, first]).counts["created"], 2)
        self.assertEqual(tracker.rows.get().pk, row.pk)
        row.refresh_from_db()
        self.assertEqual(row.item.documents.count(), 4)
        self.assertEqual(row.values, {"Status": "Accepted"})
        self.assertEqual(row.status, "pending")
        self.assertFalse(run_extraction(body.pk))
        Document.objects.filter(status="pending").update(status="completed", md_content="Reply material")
        with patch("kb.tracker_record_research.invoke", return_value={
                "done": True, "updates": [{"field": "Status", "value": "Revised"}]}) as invoke:
            self.assertTrue(run_extraction(body.pk))
            import json
            payload = json.loads(invoke.call_args.args[1][0]["content"])
            self.assertEqual(len(payload["documents"]), 4)
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(row.values, {"Status": "Accepted"})
        self.assertEqual(row.proposed_values, {"Status": "Revised"})
        self.assertEqual(self.scan([reply_mail]).counts["unchanged"], 2)
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(row.item.documents.count(), 4)
        page = self.client.get(reverse("kb:tracker", args=[tracker.kb.slug]))
        self.assertContains(page, f'id="record-{row.pk}"', count=1)
        for pk in row.item.documents.values_list("pk", flat=True):
            self.assertContains(page, reverse("kb:document_html", args=[pk]))

    def test_supplement_one_message_without_losing_thread_on_reply(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        self.form["ol_mode"] = "body"
        self.create()
        first = {**self.item, "conversationId": "inspection-2026", "subject": "Inspection report"}
        self.assertEqual(self.scan([first]).counts["created"], 1)
        tracker = self.source.kb.tracker
        row = tracker.rows.get()
        original = row.item.documents.get()
        thread = row.item.outlook_key
        row.values, row.status = {"Result": "Approved"}, "done"
        row.save()
        page = reverse("kb:manage_detail", args=[self.source.kb.slug])
        self.assertContains(self.client.get(page), f'data-append-document="{original.pk}"', count=1)
        self.assertContains(self.client.get(page), 'data-append-name="Inspection report"')
        with self.captureOnCommitCallbacks(execute=True):
            result = self.client.post(page, {"record_mode": "append", "target_document": str(original.pk),
                                             "tracker_upload_key": str(uuid4()),
                                             "file": SimpleUploadedFile("signed.txt", b"signed")}, **self.ajax).json()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["item_id"], row.item_id)
        self.assertEqual(self.source.files.count(), 1)
        answer = {**first, "internetMessageId": "<reply@example.org>", "body": "New reply"}
        self.assertEqual(self.scan([answer, first]).counts["created"], 1)
        saved = tracker.rows.get()
        self.assertEqual((saved.pk, saved.item.outlook_key, saved.values), (row.pk, thread, row.values))
        self.assertEqual(saved.item.documents.count(), 3)
        self.assertTrue(saved.item.documents.filter(original_name="signed.txt").exists())
        self.assertEqual(self.source.files.count(), 2)

    def test_distinct_threads_equal_subject_and_missing_ids_are_isolated(self):
        self.create()
        rows = [{**self.item, "internetMessageId": str(idx), "conversationId": ident}
                for idx, ident in enumerate(("alpha", "alpha", "beta", "", None))]
        self.assertEqual(self.scan(rows).counts["created"], 10)
        self.assertEqual(TrackerRow.objects.count(), 4)
        self.assertEqual(sorted(g.documents.count() for g in TrackerItem.objects.all()), [2, 2, 2, 4])
        self.assertFalse(TrackerRow.objects.filter(document__isnull=False).exists())

    def test_per_email_grouping_and_preserving_disabled_state(self):
        from kb.tracker import _queue_backfill
        self.form.update(ol_grouping="message", ol_mode="attachments")
        self.create()
        tracker = self.source.kb.tracker
        tracker.set_enabled(False)
        first = {**self.item, "conversationId": "same", "attachments": [attachment(), attachment(id="two")]}
        self.scan([first, {**first, "internetMessageId": "other"}])
        tracker.refresh_from_db()
        self.assertFalse(tracker.enabled)
        self.assertEqual(TrackerItem.objects.count(), 2)
        self.assertEqual(TrackerRow.objects.count(), 2)
        self.assertEqual(Document.objects.count(), 4)
        Document.objects.update(status="completed")
        self.assertFalse(_queue_backfill(tracker.pk, reports_only=True))
        tracker.set_enabled(True)
        self.assertEqual(len(_queue_backfill(tracker.pk, reports_only=True)), 2)
        TrackerRow.objects.update(status="done")
        tracker.fields = [{"label": "Number"}]
        tracker.schema_version += 1
        tracker.save()
        self.assertEqual(len(_queue_backfill(tracker.pk, reports_only=True)), 2)
        self.assertEqual(TrackerRow.objects.filter(status="pending").count(), 2)
        self.assertEqual(self.client.post(self.settings, {"action": "save", "ol_grouping": "thread"},
                                          **self.ajax).status_code, 400)

    def test_group_rollback_cleans_files_and_queue(self):
        self.create()
        with patch.object(sync, "_attach_mail_documents", side_effect=FolderError("write failed")):
            run = self.scan([self.item])
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.counts["created"], 0)
        self.assertFalse(TrackerItem.objects.exists())
        self.assertFalse(Document.objects.exists())
        self.assertFalse(self.source.files.exists())
        self.queue.assert_not_called()
        from django.conf import settings
        self.assertFalse(any(p.is_file() for p in Path(settings.MEDIA_ROOT).rglob("*")))
        self.assertEqual(self.scan([self.item]).counts["created"], 2)

    def test_reply_after_row_removal_reuses_group_and_other_libraries_stay_separate(self):
        self.create()
        first = {**self.item, "conversationId": "thread"}
        self.scan([first])
        row = TrackerRow.objects.get()
        original = row.item
        row.delete()
        self.scan([first])
        self.assertFalse(TrackerRow.objects.exists())
        self.scan([{**first, "internetMessageId": "reply"}])
        self.assertEqual(TrackerRow.objects.get().item, original)
        self.assertEqual(original.documents.count(), 4)
        other = KnowledgeBase.objects.create(name="other", slug="other", created_by=self.owner)
        second = KbTracker.objects.create(kb=other)
        group = second.items.create(name="other", outlook_key=original.outlook_key)
        self.assertNotEqual(group, original)
        self.assertFalse(group.documents.exists())

    def test_separate_files_do_not_create_a_tracker(self):
        self.form["ol_grouping"] = "separate"
        self.create()
        self.scan([self.item])
        self.assertFalse(KbTracker.objects.exists())
        self.assertEqual(Document.objects.filter(tracker_item=None).count(), 2)

    def test_replacement_preserves_the_current_thread_until_publish(self):
        self.form["ol_mode"] = "body"
        self.create()
        self.scan([self.item])
        old = Document.objects.get()
        old.status = "completed"
        old.save()
        sync.publish(old)
        row = TrackerRow.objects.get()
        self.scan([{**self.item, "body": "edited body"}])
        new = Document.objects.exclude(pk=old.pk).get()
        self.assertIsNone(new.tracker_item_id)
        self.assertEqual(list(row.item.documents.all()), [old])
        with patch("kb.sharepoint_sync._clean_indexes"), self.captureOnCommitCallbacks(execute=True):
            new.status = "completed"
            new.save()
            sync.publish(new)
        self.assertEqual(list(row.item.documents.all()), [new])
        self.assertEqual(TrackerRow.objects.get().pk, row.pk)

    def test_one_completed_bucket_then_outage_does_not_skip_next_bucket_on_retry(self):
        self.create()
        self.scan([])
        before = unpack(self.source)["outlook_since"]
        with patch("kb.sharepoint_client.read_url", side_effect=[
                TOKEN, ResponseLimitExceeded(), reply({"value": [self.item]}), reply(b"", status=429)]):
            SharePointSource.objects.filter(pk=self.source.pk).update(next_run_at=timezone.now())
            run, = sync.run_due()
        self.assertEqual(run.status, "failed")
        self.source.refresh_from_db()
        self.assertEqual(unpack(self.source)["outlook_since"], before)
        self.assertEqual(run.counts["created"], 2)
        self.assertEqual(self.scan([self.item]).counts["unchanged"], 2)
        self.assertEqual(Document.objects.count(), 2)

    def test_thread_attachment_retry_appears_in_list_and_poll_and_resumes_local_copy(self):
        from kb.pipeline import _process_document

        self.create()
        self.scan([self.item])
        attachment_doc = Document.objects.get(file_type="pdf")
        pair = self.source.files.get(pending=attachment_doc)
        thread_id = attachment_doc.tracker_item_id
        lease = uuid4()
        SharePointSource.objects.filter(pk=self.source.pk).update(
            lease=lease, lease_until=timezone.now() + timedelta(minutes=5))
        listing = reverse("kb:manage_detail", args=[self.source.kb.slug])
        status = reverse("kb:doc_status", args=[self.source.kb.slug])
        retry = reverse("kb:doc_retry", args=[self.source.kb.slug, attachment_doc.pk])
        cursor = self.client.get(status, {"listing": 1}).json()["cursor"]
        Document.objects.filter(pk=attachment_doc.pk).update(
            status="failed", error_msg="embedding connection failed", md_content="saved OCR")
        page = self.client.get(listing)
        self.assertContains(page, "查看失败文件并重试")
        self.assertContains(page, f'action="{retry}"', count=1)
        delta = self.client.get(status, {"listing": 1, "cursor": cursor}).json()
        self.assertIn(f'action="{retry}"', delta["rows_html"])
        self.queue.reset_mock()
        with patch("kb.sharepoint_client.read_url") as http, self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.client.post(retry, **self.ajax).json()["ok"])
            self.assertEqual(self.client.post(retry, **self.ajax).status_code, 409)
        self.queue.assert_called_once_with(attachment_doc.pk)
        http.assert_not_called()
        attachment_doc.refresh_from_db()
        self.assertEqual((attachment_doc.status, attachment_doc.md_content, attachment_doc.error_msg),
                         ("pending", "saved OCR", ""))
        delta = self.client.get(status, {"listing": 1, "cursor": delta["cursor"]}).json()
        self.assertNotIn(f'action="{retry}"', delta["rows_html"])
        self.source.refresh_from_db()
        self.assertEqual(self.source.lease, lease)
        with patch("kb.pipeline.run_ocr_with_images") as ocr, patch("kb.pipeline.run_indexing", return_value=2), \
                patch("kb.document_outline.document_index"), patch("kb.descriptions.enqueue_import"), \
                patch("kb.tracker.run_extraction_async") as extract, self.captureOnCommitCallbacks(execute=True):
            _process_document(str(attachment_doc.pk))
        ocr.assert_not_called()
        extract.assert_called_once_with(attachment_doc.pk)
        pair.refresh_from_db()
        self.assertEqual((pair.current_id, pair.pending_id), (attachment_doc.pk, None))
        self.assertEqual(pair.current.tracker_item_id, thread_id)
        self.assertEqual(pair.current.status, "completed")

    def test_failed_replacement_retry_never_overwrites_current_or_resurrects_removed_mail(self):
        self.form["ol_mode"] = "body"
        self.create()
        self.scan([self.item])
        old = Document.objects.get()
        old.status = "completed"
        old.save()
        sync.publish(old)
        self.scan([{**self.item, "body": "New mail body"}])
        pair = self.source.files.get()
        pending = pair.pending
        Document.objects.filter(pk=pending.pk).update(status="failed", md_content="saved")
        listing = reverse("kb:manage_detail", args=[self.source.kb.slug])
        retry = reverse("kb:doc_retry", args=[self.source.kb.slug, pending.pk])
        self.queue.reset_mock()
        self.client.force_login(get_user_model().objects.create_user("other-mail-admin", is_superuser=True))
        self.assertEqual(self.client.post(retry, **self.ajax).status_code, 404)
        self.client.force_login(self.owner)
        for paused, excluded in [(True, ""), (False, "removed.txt")]:
            pair.paused, pair.excluded_name = paused, excluded
            pair.save(update_fields=["paused", "excluded_name"])
            self.assertNotContains(self.client.get(listing), f'action="{retry}"')
            self.assertEqual(self.client.post(retry, **self.ajax).status_code, 409)
        self.queue.assert_not_called()
        pair.excluded_name = ""
        pair.save(update_fields=["excluded_name"])
        self.assertContains(self.client.get(listing), f'action="{retry}"')
        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(self.client.post(retry, **self.ajax).json()["ok"])
        self.queue.assert_called_once_with(pending.pk)
        pair.refresh_from_db()
        self.assertEqual((pair.current_id, pair.pending_id), (old.pk, pending.pk))
        self.assertEqual((pair.current.status, pair.pending.status), ("completed", "pending"))
        self.assertEqual(list(old.tracker_item.documents.all()), [old])

    def test_retry_failed_local_mail_does_not_redownload_or_touch_the_lease(self):
        self.create()
        self.scan([self.item])
        lease = uuid4()
        SharePointSource.objects.filter(pk=self.source.pk).update(lease=lease, lease_until=timezone.now() + timedelta(minutes=5))
        first, second = self.source.files.order_by("pk")
        second.paused = True
        second.save(update_fields=["paused"])
        Document.objects.filter(pk__in=[first.pending_id, second.pending_id]).update(
            status=Document.Status.FAILED, error_msg="stored failure")
        self.queue.reset_mock()
        with patch("kb.sharepoint_client.read_url") as http, self.captureOnCommitCallbacks(execute=True):
            listing = reverse("kb:manage_detail", args=[self.source.kb.slug])
            status = reverse("kb:doc_status", args=[self.source.kb.slug])
            self.assertContains(self.client.get(listing), 'value="retry_mail_index"')
            self.assertEqual(self.client.get(status, {"listing": 1}).json()["mail_retry_count"], 1)
            self.assertContains(self.client.get(self.settings), 'value="retry_mail_index"')
            response = self.client.post(self.settings, {"action": "retry_mail_index"}, **self.ajax)
            self.assertTrue(response.json()["ok"])
            self.assertNotIn("retry_mail_index", response.json()["activity_html"])
            self.assertEqual(self.client.get(status, {"listing": 1}).json()["mail_retry_count"], 0)
            self.assertEqual(self.client.post(self.settings, {"action":"retry_mail_index"}, **self.ajax).status_code, 400)
        http.assert_not_called()
        self.queue.assert_called_once_with(first.pending_id)
        self.assertEqual(Document.objects.get(pk=first.pending_id).status, Document.Status.PENDING)
        self.assertEqual(Document.objects.get(pk=second.pending_id).status, Document.Status.FAILED)
        self.source.refresh_from_db()
        self.assertEqual(self.source.lease, lease)
        self.client.force_login(get_user_model().objects.create_user("other-admin", is_superuser=True))
        self.assertEqual(self.client.post(self.settings, {"action":"retry_mail_index"}, **self.ajax).status_code, 404)

    def test_unreadable_attachment_does_not_advance_checkpoint_or_leak_subject(self):
        self.create()
        self.scan([])
        before = unpack(self.source)["outlook_since"]
        bad = {**self.item, "attachments": [attachment(name="Secret.pdf", contentBytes=None)]}
        run = self.scan([bad])
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.counts["created"], 1)
        self.assertNotIn("Secret.pdf", run.error)
        self.assertNotIn("Monthly", run.error)
        self.assertEqual(unpack(self.source)["outlook_since"], before)
        run = self.scan([self.item])
        self.assertEqual(run.status, "done", run.error)
        self.assertEqual(run.counts["created"], 1)
        self.assertEqual(Document.objects.count(), 2)

    def test_saved_preview_reuses_profile_without_writes_and_respects_ownership(self):
        self.create()
        preview = reverse("kb:sharepoint_test", args=[self.source.kb.slug])
        with patch("kb.sharepoint_client.read_url", side_effect=[TOKEN, reply({"value": [self.item]})]) as http:
            result = self.client.post(preview, {"ol_mode": "attachments"}).json()
            self.assertEqual(result["messages"], 1)
            self.assertEqual(result["first"], ["Inspection.pdf"])
            self.assertEqual(http.call_args.kwargs["json_body"]["top"], 1)
            self.assertIn("hasattachment:true AND size<200000", http.call_args.kwargs["json_body"]["searchQuery"])
            self.assertTrue(http.call_args.kwargs["json_body"]["includeAttachments"])
            self.assertNotIn("outlook_since", unpack(self.source))
            self.assertFalse(Document.objects.exists())
            self.assertFalse(self.source.runs.exists())
            self.client.force_login(get_user_model().objects.create_user("other"))
            self.assertEqual(self.client.post(preview).status_code, 404)
            self.assertEqual(self.client.get(self.settings).status_code, 404)
            self.assertEqual(http.call_count, 2)

    def test_reconfiguring_filters_resets_history_and_rejects_source_swaps(self):
        self.create()
        self.scan([])
        invalid = self.client.post(self.settings, {"action": "save", "sp_provider": "onedrive"}, **self.ajax)
        self.assertEqual(invalid.status_code, 400)
        saved = self.client.post(self.settings, {"action": "save", "ol_mode": "body", "ol_days": "90"}, **self.ajax)
        self.assertEqual(saved.status_code, 200)
        self.source.refresh_from_db()
        self.assertFalse(self.source.enabled)
        stored = unpack(self.source)
        self.assertNotIn("outlook_since", stored)
        self.assertEqual(stored["list_url"], LIST)
        self.assertEqual(stored["outlook"]["days"], 90)

    def test_bad_configuration_cannot_create_library_or_contact_workflow(self):
        with patch("kb.sharepoint_client.read_url") as http:
            for change in ({"ol_days": "0"}, {"ol_days": "3651"}, {"ol_sender": "not-an-address"},
                           {"sp_interval": "2"}, {"sp_auth": "bearer"}, {"ol_mode": "all"}, {"ol_grouping": "subject"},
                           {"sp_provider": "onedrive"}, {"sp_layout": "separate"},
                           {"sp_list_url": "https://example.org"}, {"sp_list_url": LIST + "&sig=secret"}):
                with self.subTest(change=change):
                    res = self.client.post(reverse("kb:manage_list"), {**self.form, **change}, **self.ajax)
                    self.assertEqual(res.status_code, 400, res.content)
                    self.assertFalse(KnowledgeBase.objects.exists())
            http.assert_not_called()
