"""Transport failures eligible for smaller Outlook queries and errors that must stop a scan."""
from unittest.mock import patch
from uuid import uuid4

import httpx
from django.test import SimpleTestCase

from kb.feed_http import ResponseInterrupted, ResponseLimitExceeded, TransferDeadlineExceeded
from kb.sharepoint_client import (FolderClient, FolderError, InterruptedDownload, ResponseTooLarge,
                                  SlowDownload, WorkflowUnavailable)
from kb.tests.test_sharepoint_sync import CONFIG, LIST, reply


class WorkflowDownloadTests(SimpleTestCase):
    def setUp(self):
        self.client = FolderClient(CONFIG, "bearer")

    def test_workflow_read_failures_are_sanitized_and_splittable(self):
        def interrupted(error):
            yield b"partial response"
            raise error

        self.enterContext(patch("kb.feed_http.resolve_target", return_value=("example.com", "203.0.113.1")))
        http = self.enterContext(patch("kb.feed_http.httpx.Client"))
        stream = http.return_value.__enter__.return_value.stream.return_value
        response = stream.__enter__.return_value
        response.status_code, response.headers = 200, {}
        for error, expected in ((httpx.ReadTimeout, "等待工作流返回数据超时"),
                                (httpx.ReadError, "连接中断"),
                                (httpx.RemoteProtocolError, "HTTP 响应不完整")):
            with self.subTest(error=error.__name__):
                exc = error("sensitive workflow URL")
                stream.__enter__.side_effect = exc if error is httpx.ReadTimeout else None
                response.iter_raw.return_value = interrupted(exc)
                with self.assertRaisesRegex(InterruptedDownload, expected) as caught:
                    self.client._call(LIST, {}, 1024)
                self.assertIsInstance(caught.exception, SlowDownload)
                self.assertNotIn("sensitive", str(caught.exception))

    def test_token_transport_errors_never_split_workflow_queries(self):
        config = dict(CONFIG, tenant_id=str(uuid4()), client_id=str(uuid4()), outlook={"mode": "both"})
        for exc in (ResponseInterrupted("ReadTimeout"), ResponseLimitExceeded(),
                    TransferDeadlineExceeded(), ValueError("sensitive token")):
            with self.subTest(exc=exc), patch("kb.sharepoint_client.read_url", side_effect=exc) as send:
                with self.assertRaisesRegex(WorkflowUnavailable, "Entra") as caught:
                    FolderClient(config, "application")._call(LIST, {}, 1024)
                self.assertNotIn("sensitive", str(caught.exception))
                self.assertEqual(send.call_count, 1)
                self.assertIn("form_body", send.call_args.kwargs)

    def test_connection_errors_and_lease_loss_do_not_retry_as_smaller_queries(self):
        with patch("kb.feed_http.resolve_target", side_effect=ValueError("sensitive DNS failure")):
            with self.assertRaises(FolderError) as dns:
                self.client._call(LIST, {}, 1024)
        with patch("kb.feed_http.resolve_target", return_value=("example.com", "203.0.113.1")), \
                patch("kb.feed_http.httpx.Client", side_effect=httpx.ConnectTimeout("sensitive address")):
            with self.assertRaises(FolderError) as connect:
                self.client._call(LIST, {}, 1024)
        for failure in (dns.exception, connect.exception):
            self.assertNotIsInstance(failure, (SlowDownload, ResponseTooLarge))
            self.assertNotIn("sensitive", str(failure))
            self.assertNotIn("过大", str(failure))
        lease = FolderError("lost lease")
        with patch("kb.sharepoint_client.read_url", side_effect=lease):
            with self.assertRaises(FolderError) as caught:
                self.client._call(LIST, {}, 1024)
        self.assertIs(caught.exception, lease)

    def test_only_outlook_gateway_timeout_is_a_splittable_status(self):
        outlook = FolderClient(dict(CONFIG, outlook={"mode": "body"}), "bearer")
        for client in (self.client, outlook):
            for status in (401, 403, 429, 503, 504):
                expected = InterruptedDownload if client is outlook and status == 504 else WorkflowUnavailable
                with self.subTest(outlook=client is outlook, status=status), \
                        patch("kb.sharepoint_client.read_url", return_value=reply(b"", status=status)):
                    with self.assertRaisesRegex(expected, f"HTTP {status}"):
                        client._call(LIST, {}, 1024)
