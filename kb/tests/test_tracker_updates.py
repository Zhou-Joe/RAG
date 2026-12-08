"""Tracker extraction updates use the same visible rows and fields as the page."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from kb.models import Document, KnowledgeBase, KbTracker, TrackerItem, TrackerRow


class TrackerUpdatesTests(TestCase):
    def setUp(self):
        owner = get_user_model().objects.create_user("tracker-updates")
        self.kb = KnowledgeBase.objects.create(name="My records", slug="live-records", created_by=owner, visibility="individual")
        self.tracker = KbTracker.objects.create(kb=self.kb, enabled=True, fields=[{"label": "Reading"}])
        self.url = reverse("kb:tracker", args=[self.kb.slug])
        self.client.force_login(owner)

    def doc(self, name):
        return Document.objects.create(kb=self.kb, original_name=name, file_type="txt", status="completed")

    def snapshot(self, **params):
        context = self.client.get(self.url, params).context
        return dict(params, updates=1, cursor=context["tracker_cursor"])

    def test_only_changed_rows_are_rendered_and_terminal_results_stop_polling(self):
        stable = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("stable.txt"), status="done",
                                           values={"Reading": "Original value"})
        target = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("running.txt"), status="pending")
        page = self.client.get(self.url)
        self.assertContains(page, '>待抽取</span>')
        self.assertContains(page, '>已完成</span>')
        self.assertNotContains(page, '⏳')
        params = self.snapshot()
        with patch("kb.views._tracker_row_data", side_effect=AssertionError("unchanged rows should not render")):
            first = self.client.get(self.url, params)
            self.assertTrue(first.json()["processing"])
            self.assertNotIn("rows_html", first.json())
            self.assertIn("no-store", first.headers["Cache-Control"])
            same = self.client.get(self.url, params).json()
            self.assertNotIn("records_html", same)
        for status in ("running", "proposed", "failed", "done"):
            TrackerRow.objects.filter(pk=target.pk).update(
                status=status, updated_at=timezone.now(), values={"Reading": "12"},
                proposed_values={"Reading": "14"} if status == "proposed" else {},
                error="synthetic extractor error" if status == "failed" else "")
            params.update(cursor=same["cursor"])
            same = self.client.get(self.url, params).json()
            self.assertEqual(same["changed"], [str(target.pk)])
            self.assertNotIn("records_html", same)
            self.assertIn('data-status="'+status+'"', same["rows_html"])
            self.assertNotIn("stable.txt", same["rows_html"])
            self.assertNotRegex(same["rows_html"], "[✓✗◆⏳]")
            self.assertEqual(same["processing"], status == "running")
            if status == "proposed":
                self.assertIn('trk-confirm', same["rows_html"])
                self.assertIn("14", same["rows_html"])
            if status == "failed":
                self.assertIn("synthetic extractor error", same["rows_html"])
                self.assertIn('trk-retry', same["rows_html"])

        stamp = stable.updated_at
        edited = self.client.post(self.url, {"action": "cell_edit", "row_id": stable.pk, "field": "Reading",
                                             "value": "Edited value"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertTrue(edited.json()["ok"])
        stable.refresh_from_db()
        self.assertEqual(stable.updated_at, stamp)
        forced = self.client.get(self.url, dict(params, cursor=same["cursor"],
                                                rows=str(stable.pk))).json()
        self.assertIn("Edited value", forced["rows_html"])
        self.assertEqual(forced["changed"], [str(stable.pk)])

    def test_page_changes_respect_visibility_pagination_and_current_permissions(self):
        peer = get_user_model().objects.create_user("tracker-other")
        hidden_kb = KnowledgeBase.objects.create(name="Private", slug="private-trk", visibility="individual", created_by=peer)
        hidden_doc = Document.objects.create(kb=hidden_kb, original_name="hidden-file", status="completed")
        hidden = TrackerRow.objects.create(tracker=self.tracker, document=hidden_doc, values={"Reading": "private-value"})
        rows = [TrackerRow.objects.create(tracker=self.tracker, document=self.doc(f"file-{n}"), status="done")
                for n in range(26)]
        params = self.snapshot(per=25, page=2)
        params.update(rows=f"{hidden.pk},{rows[-1].pk}")
        self.assertNotIn("rows_html", self.client.get(self.url, params).json())
        TrackerRow.objects.filter(pk=rows[-1].pk).delete()
        data = self.client.get(self.url, params).json()
        self.assertEqual(data["total"], 25)
        self.assertIn("file-0", data["records_html"])
        self.assertNotIn("hidden-file", data["records_html"])
        self.assertNotIn("private-value", data["records_html"])
        self.assertNotIn("updates=1", data["records_html"])
        self.client.force_login(peer)
        self.assertEqual(self.client.get(self.url, params).status_code, 404)

    def test_a_cache_miss_recovers_only_changed_rows(self):
        from django.core.cache import cache
        row = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("pending.txt"), status="running")
        stable = TrackerRow.objects.create(tracker=self.tracker, document=self.doc("stable.txt"), status="done")
        params = self.snapshot()
        cache.delete(f'tracker-page:{self.kb.created_by_id}:{self.kb.pk}:{params["cursor"]}')
        TrackerRow.objects.filter(pk=row.pk).update(status="done", values={"Reading": "recovered"}, updated_at=timezone.now())
        result = self.client.get(self.url, params).json()
        self.assertEqual(set(result["versions"]), {str(row.pk), str(stable.pk)})
        self.assertNotIn("records_html", result)
        self.assertNotIn("rows_html", result)
        result = self.client.get(self.url, dict(params, cursor=result["cursor"], rows=str(row.pk))).json()
        self.assertEqual(result["changed"], [str(row.pk)])
        self.assertIn("recovered", result["rows_html"])
        self.assertNotIn("stable.txt", result["rows_html"])

    def test_backfill_from_an_empty_page_exposes_the_entire_queue_before_the_worker_starts(self):
        params = self.snapshot()
        self.doc("single.txt")
        item = TrackerItem.objects.create(tracker=self.tracker, name="One record")
        for name in ("part A.txt", "part B.txt"):
            doc = self.doc(name)
            Document.objects.filter(pk=doc.pk).update(tracker_item=item)
        with patch("kb.tracker.threading.Thread") as worker:
            response = self.client.post(self.url, {"action": "backfill"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
            self.assertTrue(response.json()["ok"])
            worker.return_value.start.assert_called_once()
        data = self.client.get(self.url, params).json()
        self.assertTrue(data["processing"])
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["records_html"].count('data-status="pending"'), 2)
        self.assertIn("part A.txt", data["records_html"])
        self.assertIn("part B.txt", data["records_html"])
