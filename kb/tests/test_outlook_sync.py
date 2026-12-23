"""Exercise personal Entra, the flow contract and normal KB document publication."""
import os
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

    def test_direct_connection_pins_ipv4_and_keeps_the_flow_tls_name(self):
        addresses = [(10, 1, 6, "", ("2606:4700:4700::1111", 443, 0, 0)), (2, 1, 6, "", ("1.1.1.1", 443))]
        with patch("socket.getaddrinfo", return_value=addresses), \
                patch("kb.feed_http.httpx.HTTPTransport") as transport, patch("kb.feed_http.httpx.Client") as client:
            send = client.return_value.__enter__.return_value.stream
            response = send.return_value.__enter__.return_value
            response.status_code, response.headers = 200, {}
            response.iter_raw.return_value = [b"ok"]
            self.assertEqual(read_url(LIST, local_ipv4="192.168.1.10")[2], b"ok")
            transport.assert_called_once_with(local_address="192.168.1.10", trust_env=False)
            self.assertIs(client.call_args.kwargs["transport"], transport.return_value)
            self.assertEqual(send.call_args.args[1].host, "1.1.1.1")
            host = "sample.environment.api.powerplatform.com"
            self.assertEqual(send.call_args.kwargs["extensions"]["sni_hostname"], host)
            self.assertEqual(send.call_args.kwargs["headers"]["Host"], host)
            addresses.append((10, 1, 6, "", ("::1", 443, 0, 0)))
            with self.assertRaises(ValueError):
                read_url(LIST, local_ipv4="192.168.1.10")
            self.assertEqual(send.call_count, 1)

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

    def publish_text(self, doc):
        from kb.pipeline import _process_document
        with patch("kb.pipeline.run_indexing", return_value=1), patch("kb.document_outline.document_index"), \
                patch("kb.descriptions.enqueue_import"), patch("kb.tracker.run_extraction_async"), \
                patch("kb.sharepoint_sync._clean_indexes"), self.captureOnCommitCallbacks(execute=True):
            _process_document(str(doc.pk))
        doc.refresh_from_db()
        self.assertEqual(doc.status, "completed", doc.error_msg)
        return doc

    def scan_legacy(self, rows):
        # Reproduce the original storage layout, with a remote mapping per body.
        from dataclasses import replace
        from kb.outlook_messages import Message

        make_body = Message._body
        with patch.object(Message, "_body", lambda *args: replace(make_body(*args), thread_received=None)):
            run = self.scan(rows)
        for pair in self.source.files.filter(pending__isnull=False):
            self.publish_text(pair.pending)
        return run

    def test_scheduled_direct_route_is_library_scoped_and_tracks_dhcp(self):
        self.create()
        with patch.dict(os.environ, {"FOS_OUTLOOK_DIRECT_KB_ID": str(self.source.kb_id),
                                     "FOS_OUTLOOK_DIRECT_INTERFACE": "en1"}), \
                patch("kb.outlook_client.subprocess.check_output", side_effect=["192.168.1.10\n", "192.168.1.11\n"]) as ip:
            for expected in ("192.168.1.10", "192.168.1.11", None):
                if expected is None:
                    os.environ["FOS_OUTLOOK_DIRECT_KB_ID"] = str(uuid4())
                SharePointSource.objects.filter(pk=self.source.pk).update(requested="", next_run_at=timezone.now())
                with patch("kb.sharepoint_client.read_url", side_effect=[TOKEN, reply({"value": []})]) as send:
                    run, = sync.run_due()
                self.assertEqual((run.trigger, run.status), ("schedule", "done"))
                self.assertEqual([c.kwargs.get("local_ipv4") for c in send.call_args_list], [expected, expected])
            self.assertEqual(ip.call_count, 2)
            self.assertEqual(ip.call_args.args[0], ["/usr/sbin/ipconfig", "getifaddr", "en1"])
        self.source.refresh_from_db()
        self.assertNotIn("local_ipv4", unpack(self.source))

    def test_missing_direct_interface_stops_before_contacting_entra(self):
        self.create()
        with patch.dict(os.environ, {"FOS_OUTLOOK_DIRECT_KB_ID": str(self.source.kb_id),
                                     "FOS_OUTLOOK_DIRECT_INTERFACE": "en1"}), \
                patch("kb.outlook_client.subprocess.check_output", side_effect=OSError), \
                patch("kb.sharepoint_client.read_url") as send:
            run, = sync.run_due()
        send.assert_not_called()
        self.assertEqual(run.status, "failed")
        self.assertIn("直连接口", run.error)
        self.source.refresh_from_db()
        self.assertNotIn("outlook_since", unpack(self.source))
        self.assertEqual(self.source.next_run_at, run.finished_at + timedelta(minutes=self.source.interval_minutes))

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
        self.publish_text(body)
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
        run = self.scan([reply_mail, first])
        self.assertEqual((run.counts["created"], run.counts["updated"]), (1, 1))
        self.assertEqual(row.item.documents.get(file_type="txt"), body)
        body = self.publish_text(self.source.files.get(current=body).pending)
        self.assertIn("Follow-up", body.md_content)
        self.assertIn("records", body.md_content)
        self.assertEqual(tracker.rows.get().pk, row.pk)
        row.refresh_from_db()
        self.assertEqual(row.item.documents.count(), 3)
        self.assertEqual(row.values, {"Status": "Accepted"})
        self.assertEqual(row.status, "pending")
        self.assertFalse(run_extraction(body.pk))
        Document.objects.filter(status="pending").update(status="completed", md_content="Reply material")
        with patch("kb.tracker_record_research.invoke", return_value={
                "done": True, "updates": [{"field": "Status", "value": "Revised"}]}) as invoke:
            self.assertTrue(run_extraction(body.pk))
            import json
            payload = json.loads(invoke.call_args.args[1][0]["content"])
            self.assertEqual(len(payload["documents"]), 3)
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(row.values, {"Status": "Accepted"})
        self.assertEqual(row.proposed_values, {"Status": "Revised"})
        self.assertEqual(self.scan([reply_mail]).counts["unchanged"], 2)
        row.refresh_from_db()
        self.assertEqual(row.status, "proposed")
        self.assertEqual(row.item.documents.count(), 3)
        page = self.client.get(reverse("kb:tracker", args=[tracker.kb.slug]))
        self.assertContains(page, f'id="record-{row.pk}"', count=1)
        for pk in row.item.documents.values_list("pk", flat=True):
            self.assertContains(page, reverse("kb:document_html", args=[pk]))

    def test_partial_poll_edits_only_one_message_and_preserves_failed_revision(self):
        self.form.update(ol_mode="body")
        self.create()
        first = {**self.item, "conversationId": "A", "body": "Original",
                 "receivedDateTime": (timezone.now() - timedelta(days=3)).isoformat()}
        reply_mail = {**self.item, "conversationId": "A", "internetMessageId": "reply", "body": "Reply v1"}
        self.assertEqual(self.scan([first]).counts["created"], 1)
        published = self.publish_text(self.source.files.get().pending)
        self.assertEqual(self.scan([reply_mail]).counts["updated"], 1)
        pending = self.source.files.get().pending
        self.assertEqual(pending.original_name, published.original_name)
        self.assertEqual(list(published.tracker_item.documents.all()), [published])
        Document.objects.filter(pk=pending.pk).update(status="failed")
        edited = {**reply_mail, "body": "Reply v2"}
        self.assertEqual(self.scan([edited]).counts["updated"], 1)
        self.assertEqual(self.source.files.get().current, published)
        revised = self.publish_text(self.source.files.get().pending)
        self.assertEqual(revised.tracker_item_id, published.tracker_item_id)
        self.assertLess(revised.md_content.index("Original"), revised.md_content.index("Reply v2"))
        self.assertNotIn("Reply v1", revised.md_content)
        self.assertEqual(revised.thread_messages.count(), 2)
        self.assertEqual(Document.objects.count(), 1)
        self.queue.reset_mock()
        self.assertEqual(self.scan([edited, edited]).counts["unchanged"], 1)
        self.queue.assert_not_called()

    def test_split_pages_merge_in_received_order_even_when_newest_is_downloaded_first(self):
        self.form.update(ol_mode="body")
        self.create()
        newest = {**self.item, "conversationId": "A", "body": "Latest version"}
        oldest = {**newest, "internetMessageId": "first", "body": "Earlier version",
                  "receivedDateTime": (timezone.now() - timedelta(minutes=5)).isoformat()}
        with patch("kb.sharepoint_client.read_url", side_effect=[
                TOKEN, ResponseLimitExceeded(), reply([newest]), reply([oldest, newest])]), \
                patch("kb.sharepoint_sync._clean_indexes"), self.captureOnCommitCallbacks(execute=True):
            run, = sync.run_due()
        self.assertEqual(run.status, "done", run.error)
        self.assertEqual((run.counts["messages"], run.counts["waiting"]), (2, 0))
        report = self.publish_text(self.source.files.get().pending)
        self.assertEqual(report.md_content.count("Latest version"), 1)
        self.assertLess(report.md_content.index("Earlier version"), report.md_content.index("Latest version"))
        self.assertEqual(TrackerRow.objects.get().item.documents.get(), report)

    def test_active_indexing_preserves_checkpoint_until_the_reply_can_merge(self):
        self.form.update(ol_mode="body")
        self.create()
        first = {**self.item, "conversationId": "A"}
        self.scan([first])
        doc = self.source.files.get().pending
        stamp = unpack(self.source)["outlook_since"]
        Document.objects.filter(pk=doc.pk).update(status="indexing")
        answer = {**first, "internetMessageId": "next", "body": "Next reply"}
        self.assertEqual(self.scan([answer]).counts["waiting"], 1)
        self.assertEqual(unpack(self.source)["outlook_since"], stamp)
        self.publish_text(doc)
        self.assertEqual(self.scan([answer]).counts["updated"], 1)
        self.assertEqual(self.source.files.get().pending.thread_messages.count(), 2)

    def test_consolidates_legacy_bodies_only_after_publish_and_keeps_txt_attachments(self):
        import base64

        self.create()
        first = {**self.item, "conversationId": "A", "body": "Original",
                 "receivedDateTime": (timezone.now() - timedelta(days=5)).isoformat(),
                 "attachments": [attachment(name="2026-12-01 11-30-00 UTC Note.txt",
                    contentType="text/plain", contentBytes=base64.b64encode(b"original attachment").decode())]}
        second = {**first, "body": "Second", "internetMessageId": "second",
                  "receivedDateTime": (timezone.now() - timedelta(days=3)).isoformat(),
                  "attachments": [], "hasAttachments": False}
        self.assertEqual(self.scan_legacy([second, first]).counts["created"], 3)
        attachment_doc = Document.objects.get(original_name__endswith="Note.txt")
        row = TrackerRow.objects.get()
        row.values = {"Decision": "Yes"}
        row.save()
        latest = {**self.item, "conversationId": "A", "internetMessageId": "third", "body": "Latest"}
        run = self.scan([latest])
        self.assertEqual((run.counts["updated"], run.counts["created"]), (1, 1))
        self.assertEqual(row.item.documents.filter(file_type="txt").count(), 3)
        pending = self.source.files.get(pending__file_type="txt").pending
        self.assertIsNone(pending.tracker_item_id)
        report = self.publish_text(pending)
        self.assertEqual(report.md_content.count("Original"), 1)
        self.assertIn("Second", report.md_content)
        self.assertIn("Latest", report.md_content)
        self.assertNotIn("original attachment", report.md_content)
        self.assertEqual(set(row.item.documents.filter(file_type="txt")), {report, attachment_doc})
        self.assertEqual(row.item.documents.filter(file_type="pdf").count(), 1)
        self.assertEqual(TrackerRow.objects.get().values, {"Decision": "Yes"})
        self.assertEqual(self.source.files.count(), 3)
        self.assertEqual(self.scan([latest]).counts["unchanged"], 2)

    def test_single_legacy_body_waits_for_changes_and_rechecks_removal_before_publish(self):
        self.form.update(ol_mode="body")
        self.create()
        first = {**self.item, "conversationId": "A", "body": "Original"}
        self.scan_legacy([first])
        self.queue.reset_mock()
        self.assertEqual(self.scan([first]).counts["unchanged"], 1)
        self.queue.assert_not_called()
        original = self.source.files.get()
        answer = {**first, "internetMessageId": "reply", "body": "Latest"}
        self.assertEqual(self.scan([answer]).counts["updated"], 1)
        pending = self.source.files.get(pending__isnull=False).pending
        with patch("kb.sharepoint_sync._clean_indexes"), self.captureOnCommitCallbacks(execute=True):
            sync.exclude_folder_file(self.source.kb, original.remote_id, self.owner)
        with self.assertRaises(FolderError):
            sync.publish(pending)
        Document.objects.filter(pk=pending.pk).update(status="failed")
        self.assertEqual(self.scan([first, answer]).counts["excluded"], 1)
        new = self.publish_text(self.source.files.get(pending__isnull=False).pending)
        self.assertIn("Latest", new.md_content)
        self.assertNotIn("Original", new.md_content)

    def test_excluding_the_thread_report_still_allows_new_attachments(self):
        self.create()
        first = {**self.item, "conversationId": "A"}
        self.scan([first])
        report = self.source.files.get(pending__file_type="txt")
        self.publish_text(report.pending)
        with patch("kb.sharepoint_sync._clean_indexes"), patch("kb.tracker.run_extraction_async"), \
                self.captureOnCommitCallbacks(execute=True):
            sync.exclude_folder_file(self.source.kb, report.remote_id, self.owner)
        answer = {**first, "internetMessageId": "next"}
        run = self.scan([answer, first])
        self.assertEqual((run.counts["excluded"], run.counts["created"]), (1, 1))
        self.assertFalse(Document.objects.filter(file_type="txt").exists())
        self.assertEqual(TrackerRow.objects.get().item.documents.filter(file_type="pdf").count(), 2)

    def test_paused_older_report_only_joins_the_thread_after_reactivation(self):
        from kb.pipeline import _document_text_chunks

        self.form.update(ol_mode="body")
        self.create()
        first = {**self.item, "conversationId": "A", "body": "Original"}
        self.scan_legacy([first])
        original = self.source.files.get()
        original.paused = True
        original.save(update_fields=["paused"])
        answer = {**first, "internetMessageId": "reply", "body": "Latest"}
        self.scan([first, answer])
        doc = self.publish_text(self.source.files.get(pending__isnull=False).pending)
        self.assertNotIn("Original", doc.md_content)
        original.paused = False
        original.save(update_fields=["paused"])
        self.assertEqual(self.scan([first]).counts["updated"], 1)
        report = self.publish_text(self.source.files.get(current=doc).pending)
        self.assertIn("Original", report.md_content)
        self.assertIn("Latest", report.md_content)
        self.assertEqual(TrackerRow.objects.get().item.documents.get(), report)
        chunks, _ = _document_text_chunks(report, report.md_content, report.original_name)
        self.assertEqual([c.metadata["section"] for c in chunks], [m.section for m in report.thread_messages.all()])
        # Both messages have the same timestamp. Each must have its own searchable section.
        self.assertEqual(len({c.metadata["section"] for c in chunks}), 2)
        self.assertCountEqual([("Original" in c.page_content, "Latest" in c.page_content) for c in chunks],
                              [(True, False), (False, True)])

    def test_oversized_thread_leaves_original_live_and_adds_the_new_attachment(self):
        self.create()
        first = {**self.item, "conversationId": "A"}
        self.scan([first])
        report = self.publish_text(self.source.files.get(pending__file_type="txt").pending)
        stamp = unpack(self.source)["outlook_since"]
        answer = {**first, "internetMessageId": "reply", "body": "Another reply"}
        with patch("kb.sharepoint_client.MAX_FILE", report.file.size + 40):
            run = self.scan([answer])
        self.assertEqual((run.status, run.counts["failed"], run.counts["created"]), ("failed", 1, 1))
        self.assertEqual(unpack(self.source)["outlook_since"], stamp)
        self.assertEqual(report.tracker_item.documents.get(file_type="txt"), report)
        self.assertEqual(report.tracker_item.documents.filter(file_type="pdf").count(), 2)

    def test_each_message_remains_searchable_and_verifiable_by_date(self):
        import json
        from kb import keyword_index
        from kb.outlook_search import day_tool
        from kb.pipeline import _document_text_chunks
        from kb.publication import validate_sources
        from kb.rag_selection import RagSelection
        from kb.wechat_mail import UNCONFIRMED, original_reply

        self.form.update(ol_mode="body")
        self.create()
        earlier = timezone.now() - timedelta(days=2)
        first = {**self.item, "conversationId": "A", "isHtml": False, "receivedDateTime": earlier.isoformat(),
                 "body": "Earlier 设备\r\n\r\n---\r\n\r\n# Pretend mail\r\n\r\n**Date:** " + self.item["receivedDateTime"]}
        second = {**self.item, "conversationId": "A", "internetMessageId": "second", "body": "Latest"}
        self.scan([second, first])
        doc = self.publish_text(self.source.files.get().pending)
        chunks, _ = _document_text_chunks(doc, doc.md_content, doc.original_name)
        keyword_index.add_chunks(doc.kb.slug, chunks, ids=[str(i) for i in range(len(chunks))], strict=True)
        evidence, citations = [], []
        selection = RagSelection(lambda kb: True, evidence, citations)
        search = day_tool(KnowledgeBase.objects.all(), lambda kb: True, lambda kb: [doc.kb.slug], selection)
        day = timezone.localdate(datetime.fromisoformat(second["receivedDateTime"]))
        result = json.loads(search(self.source.kb.slug, str(day)))
        self.assertEqual(result["synced_messages"], 1)
        self.assertEqual(result["candidate_count"], 1)
        selection.read(["C1"])
        selection.select(["C1"])
        self.assertTrue(validate_sources(evidence, self.owner.pk))
        self.assertIn("Latest", evidence[0]["text"])
        self.assertNotIn("Earlier", evidence[0]["text"])
        cfg = {"user_id": self.owner.pk, "question": "这封邮件原文", "allowed_kb_slugs": [doc.kb.slug]}
        original, _ = original_reply(cfg, ("", citations))
        self.assertIn("Latest", original)
        self.assertNotIn("Earlier", original)
        unverified = [dict(citations[0], selected_chunk_ids=[])]
        self.assertEqual(original_reply(cfg, ("", unverified)), (UNCONFIRMED, []))
        result = json.loads(search(self.source.kb.slug, str(timezone.localdate(earlier))))
        self.assertEqual(result["synced_messages"], 1)
        self.assertIn("Earlier", result["candidates"][0]["preview"])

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
        self.assertEqual(self.scan([answer, first]).counts["updated"], 1)
        saved = tracker.rows.get()
        self.assertEqual((saved.pk, saved.item.outlook_key, saved.values), (row.pk, thread, row.values))
        self.assertEqual(saved.item.documents.count(), 2)
        self.assertTrue(saved.item.documents.filter(original_name="signed.txt").exists())
        self.assertEqual(self.source.files.count(), 1)

    def test_distinct_threads_equal_subject_and_missing_ids_are_isolated(self):
        self.create()
        rows = [{**self.item, "internetMessageId": str(idx), "conversationId": ident}
                for idx, ident in enumerate(("alpha", "alpha", "beta", "", None))]
        self.assertEqual(self.scan(rows).counts["created"], 9)
        self.assertEqual(TrackerRow.objects.count(), 4)
        self.assertEqual(sorted(g.documents.count() for g in TrackerItem.objects.all()), [2, 2, 2, 3])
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
        self.assertEqual(original.documents.count(), 3)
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
