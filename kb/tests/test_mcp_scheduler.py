"""MCP can run independently without stealing jobs from the regular scheduler."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from kb.feeds import run_due
from kb.models import (
    FeedReportPlan, FeedRun, FeedSchedulerState, KnowledgeBase, KnowledgeFeed, SharePointSource,
)


class MCPSchedulerTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.due = self.now - timedelta(minutes=1)
        self.owner = get_user_model().objects.create_user("scheduler", is_superuser=True, is_staff=True)
        self.kb = KnowledgeBase.objects.create(name="Orders", slug="orders", is_folder=True, created_by=self.owner)
        # Keep claim, lease fencing, schedule advancement and publication real. No outbound requests.
        self.fetch = self.enterContext(patch("kb.feed_http.fetch_batch", return_value=(None, "")))

    def feed(self, source=None, **overrides):
        spec = {"source_type": source} if source else {}
        defaults = dict(kb=self.kb, created_by=self.owner, url="https://example.test/feed",
                        adapter_spec=spec, next_run_at=self.due)
        return KnowledgeFeed.objects.create(**{**defaults, **overrides})

    def assert_tick(self, *expected, mcp_only=False):
        runs = run_due(self.now, mcp_only=True) if mcp_only else run_due(self.now)
        self.assertCountEqual([run.feed_id for run in runs], [feed.pk for feed in expected])
        for run in runs:
            self.assertEqual(run.trigger, "cron")
            self.assertEqual(run.status, "completed", run.error)

    def test_default_scheduler_owns_every_source_without_mcp_heartbeat(self):
        self.assert_tick(self.feed("mcp"), self.feed(), self.feed("api"), self.feed("browser"))
        self.assert_tick(mcp_only=True)

    def test_live_worker_leaves_all_non_mcp_sources_for_default_scheduler(self):
        mcp = self.feed("mcp")
        legacy = self.feed(adapter_spec={"body_fields": [{"label": "Count", "path": "count"}]})
        FeedSchedulerState.objects.create(key="mcp", heartbeat_at=self.now - timedelta(seconds=179))
        self.assert_tick(self.feed(), legacy, self.feed("api"), self.feed("browser"))
        self.assertFalse(mcp.runs.exists())
        self.assert_tick(mcp, mcp_only=True)
        self.assert_tick()

    def test_default_scheduler_resumes_mcp_when_only_its_heartbeat_is_stale(self):
        FeedSchedulerState.objects.create(key="default", heartbeat_at=self.now)
        FeedSchedulerState.objects.create(key="mcp", heartbeat_at=self.now - timedelta(minutes=3))
        self.assert_tick(self.feed("mcp"), self.feed("api"))
        self.assert_tick(mcp_only=True)

    def test_expired_lease_cleanup_respects_the_same_partition(self):
        def expired(source):
            feed = self.feed(source, next_run_at=None, lease_token="expired", lease_until=self.due)
            return feed.runs.create(status="running", trigger="cron", lease_token=feed.lease_token)

        def assert_status(run, status):
            run.refresh_from_db()
            self.assertEqual(run.status, status)
            self.assertEqual(run.feed.lease_token, "expired" if status == "running" else "")

        FeedSchedulerState.objects.create(key="mcp", heartbeat_at=self.now)
        mcp, browser = expired("mcp"), expired("browser")
        self.assert_tick(mcp_only=True)
        assert_status(mcp, "failed")
        assert_status(browser, "running")
        second_mcp, legacy = expired("mcp"), expired(None)
        self.assert_tick()
        assert_status(second_mcp, "running")
        assert_status(browser, "failed")
        assert_status(legacy, "failed")
        self.fetch.assert_not_called()

    def test_once_runs_only_due_mcp_pulls_and_sets_only_mcp_heartbeat(self):
        mcp = self.feed("mcp")
        self.feed("mcp", enabled=False)
        self.feed("mcp", mode="push")
        self.feed("mcp", next_run_at=self.now + timedelta(hours=1))
        self.feed("browser")
        self.feed("api")
        self.feed()
        inbox = KnowledgeBase.objects.create(name="Inbox", slug="inbox", is_folder=True, created_by=self.owner)
        outlook = SharePointSource.objects.create(kb=inbox, provider="outlook", enabled=True, next_run_at=self.due)
        report = FeedReportPlan.objects.create(feed=mcp, created_by=self.owner, enabled=True, schedule_mode="cron",
                                               next_run_at=self.due, cron="0 * * * *")
        errors = StringIO()
        call_command("run_mcp_scheduler", once=True, stdout=StringIO(), stderr=errors)
        self.assertFalse(errors.getvalue())
        state = FeedSchedulerState.objects.get()
        self.assertEqual(state.key, "mcp")
        self.assertGreaterEqual(state.heartbeat_at, self.now)
        run = FeedRun.objects.get()
        self.assertEqual(run.feed_id, mcp.pk)
        self.assertEqual(run.status, "completed", run.error)
        self.fetch.assert_called_once()
        outlook.refresh_from_db()
        report.refresh_from_db()
        self.assertEqual(outlook.next_run_at, self.due)
        self.assertFalse(outlook.runs.exists())
        self.assertEqual(report.next_run_at, self.due)
        self.assertFalse(report.deliveries.exists())
