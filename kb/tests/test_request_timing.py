"""The queue check behind the door shows how long signed-in requests take in the app, and the background work the trace does not follow."""
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from fos_rag import request_timing
from kb.models import Document, KbTracker, KnowledgeBase, TrackerRow, TrackerSheet, TrackerSheetSource


class RequestTimingTests(TestCase):
    def setUp(self):
        request_timing.clear()
        self.enterContext(override_settings(DATA_DIR=Path(self.enterContext(TemporaryDirectory())),
                                            MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.owner = get_user_model().objects.create_user("timing-owner", is_staff=True)
        self.kb = KnowledgeBase.objects.create(name="查表库", slug="timing-lib", visibility="individual", created_by=self.owner)
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "设备编号"}])
        self.document = Document.objects.create(kb=self.kb, original_name="定检报告.pdf", md_content="设备 ABC-1 合格",
                                                status="completed", file_type="pdf")
        self.client.force_login(self.owner)
        self.monitor = "/health/queue/"

    def test_a_signed_in_request_keeps_its_time_and_its_statement_count_but_no_query_values(self):
        self.client.get(reverse("kb:ask") + "?ticket=ticket-42&kind=kb")
        self.client.get("/kb/analysis/files/" + "x" * 48 + "/parts")
        body = self.client.get(self.monitor).json()["requests"]
        # Newest first, and the queue check itself is left out.
        self.assertEqual([(row["method"], row["path"]) for row in body["recent"][:2]],
                         [("GET", "/kb/analysis/files/…/parts"), ("GET", "/kb/ask/")])
        page = body["recent"][1]
        self.assertEqual((page["params"], page["user"], page["status"]), (["kind", "ticket"], self.owner.pk, 200))
        self.assertGreaterEqual(page["ms"], 0)
        self.assertGreaterEqual(page["db_ms"], 0)
        self.assertGreaterEqual(page["queries"], 1)
        self.assertEqual("slow_sql" in page, page["ms"] >= request_timing.SLOW_MS)
        self.assertNotIn("ticket-42", json.dumps(body))
        self.assertNotIn("/health/queue/", json.dumps(body["paths"]))
        entry = next(row for row in body["paths"] if row["path"] == "/kb/ask/")
        self.assertEqual((entry["method"], entry["n"], entry["last_n"]), ("GET", 1, 1))
        self.assertGreaterEqual(entry["p90_ms"], entry["median_ms"])

    def test_a_slow_request_shows_which_statements_took_the_time_without_their_values(self):
        queries = request_timing.Queries()
        queries.count, queries.ms = 3, 2450.0
        queries.slowest = [(2400.0, "SELECT * FROM t WHERE name = '设备 ABC-1' AND id = 7")]
        request = RequestFactory().get("/kb/manage/timing-lib/", {"q": "设备 ABC-1"})
        request.user = self.owner
        request_timing.keep(request, HttpResponse(status=200), queries, time.perf_counter() - 2.6)
        slow = request_timing.report()["slow"][0]
        self.assertEqual((slow["method"], slow["path"], slow["user"], slow["params"]), ("GET", "/kb/manage/timing-lib/", self.owner.pk, ["q"]))
        self.assertAlmostEqual(slow["ms"], 2600, delta=100)
        self.assertEqual(slow["slow_sql"], [{"ms": 2400, "sql": "SELECT * FROM t WHERE name = '…' AND id = 7"}])
        self.assertNotIn("ABC-1", json.dumps(slow))

    def test_an_ordinary_anonymous_request_is_not_kept_and_a_slow_one_is(self):
        self.client.logout()
        self.client.get(reverse("kb:ask"))
        self.assertEqual(request_timing.report()["recent"], [])
        request = RequestFactory().get("/kb/somewhere/")
        request.user = AnonymousUser()
        request_timing.keep(request, HttpResponse(), request_timing.Queries(), time.perf_counter() - 5)
        kept = request_timing.report()["slow"][0]
        self.assertEqual((kept["path"], kept["user"], kept["status"]), ("/kb/somewhere/", None, 200))
        self.assertGreaterEqual(kept["ms"], request_timing.SLOW_MS)

    def test_detailed_diagnostics_require_active_staff(self):
        self.client.logout()
        for user in (None, get_user_model().objects.create_user("regular-reader")):
            if user:
                self.client.force_login(user)
            basic = self.client.get(self.monitor)
            self.assertEqual(set(basic.json()), {"pending", "ocr", "indexing"})
            self.assertIn("no-store", basic["Cache-Control"])
            self.assertEqual(self.client.get(self.monitor, {"lookup": self.kb.slug}).status_code, 403)

    def test_staff_diagnostics_respect_the_readable_libraries(self):
        TrackerRow.objects.create(tracker=self.tracker, document=self.document, status="done")
        operator = get_user_model().objects.create_user("second-operator", is_staff=True)
        self.client.force_login(operator)
        body = self.client.get(self.monitor, {"lookup": self.kb.slug, "trackers": 1}).json()
        self.assertFalse(body["lookup_test"]["ok"])
        self.assertIsNone(body["lookup_test"]["total_matched"])
        self.assertEqual(body["trackers"], [])

    def test_the_queue_check_times_a_lookup_without_showing_any_cell(self):
        TrackerRow.objects.create(tracker=self.tracker, document=self.document, status="done", values={"设备编号": "ABC-1"})
        lookup = self.client.get(self.monitor + "?lookup=timing-lib&q=ABC").json()["lookup_test"]
        self.assertEqual((lookup["ok"], lookup["total_matched"], lookup["rows"], type(lookup["ms"]).__name__), (True, 1, 1, "int"))
        self.assertNotIn("ABC-1", json.dumps(lookup))
        missing = self.client.get(self.monitor + "?lookup=no-such-library").json()["lookup_test"]
        self.assertEqual((missing["ok"], missing["error"]), (False, "知识库「no-such-library」不存在。"))

    def test_the_queue_check_times_the_write_lock_and_shows_the_background_work(self):
        sheet = TrackerSheet.objects.create(tracker=self.tracker, definition={"source": "records"})
        TrackerSheetSource.objects.create(sheet=sheet, document=self.document, status="running")
        TrackerRow.objects.create(tracker=self.tracker, document=self.document, status="done", values={"设备编号": "ABC-1"})
        body = self.client.get(self.monitor).json()
        self.assertIsInstance(body["write_lock_ms"], int)
        background = body["background"]
        self.assertEqual([(row["kb"], row["source"], row["sources"], row["running"]["document"], type(row["running"]["for_s"]).__name__)
                          for row in background["sheets"]], [("timing-lib", "records", {"running": 1}, "定检报告.pdf", "int")])
        self.assertEqual(background["tracker_rows"], {"done": 1})
        self.assertEqual(background["answers"], [])
        self.assertEqual(sorted(background["descriptions"]), ["doc_queued", "doc_running", "kb_queued", "kb_running"])
        self.assertEqual(sorted(body["checks"]), ["counters", "hit", "kept", "replayed"])
        tables = self.client.get(self.monitor + "?trackers=1").json()["trackers"]
        self.assertEqual([(row["tracker__kb__slug"], row["rows"], row["done"]) for row in tables], [("timing-lib", 1, 1)])

    def test_running_sheet_is_selected_before_the_limit_with_bounded_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from kb.views import _background_work
        TrackerSheet.objects.bulk_create([TrackerSheet(tracker=self.tracker, definition={"source": "records"})
                                          for _ in range(40)])
        active = TrackerSheet.objects.create(tracker=self.tracker, definition={"source": "documents"})
        TrackerSheetSource.objects.create(sheet=active, document=self.document, status="running")
        with CaptureQueriesContext(connection) as queries:
            result = _background_work(KnowledgeBase.objects.filter(pk=self.kb.pk), TrackerRow.objects.all())
        self.assertLessEqual(len(queries), 6)
        self.assertTrue(result["sheets_truncated"])
        self.assertEqual(len(result["sheets"]), 40)
        self.assertEqual(result["sheets"][0]["running"]["document"], self.document.original_name)
        self.assertEqual(result["sheets"][0]["sources"], {"running": 1})

    def test_a_failing_statement_is_still_measured_and_raised(self):
        from django.db import connection
        from django.db.utils import OperationalError

        queries = request_timing.Queries()
        with connection.execute_wrapper(queries):
            with self.assertRaises(OperationalError):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT * FROM no_such_table_timing")
        self.assertEqual((queries.count, len(queries.slowest)), (1, 1))
        self.assertIn("no_such_table_timing", queries.slowest[0][1])
