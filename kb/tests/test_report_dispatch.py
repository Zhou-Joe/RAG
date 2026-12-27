"""Scheduler concurrency tests with no outbound transport."""

from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from django.utils import timezone

from kb.report_dispatch import dispatch, worker_count


class ReportDispatchTests(SimpleTestCase):
    def test_parallel_plans_ordered_occurrences_and_stable_results(self):
        now = timezone.now()
        queue = [
            SimpleNamespace(
                plan=plan, plan_id=plan, status="pending", scheduled_for=now + timedelta(minutes=i)
            )
            for i, plan in enumerate([1, 2, 1, 2])
        ]
        first = Barrier(2, timeout=5)
        times = {1: [], 2: []}

        def send(plan, delivery, as_of):
            self.assertEqual(delivery.scheduled_for, as_of)
            times[plan].append(as_of)
            if len(times[plan]) == 1:
                first.wait()
            delivery.status = "accepted"
            return delivery

        self.assertEqual(dispatch(queue, send, 2), queue)
        self.assertEqual(times[1], [queue[0].scheduled_for, queue[2].scheduled_for])
        self.assertEqual(times[2], [queue[1].scheduled_for, queue[3].scheduled_for])

    def test_blocked_occurrence_keeps_later_occurrences_of_same_plan_pending(self):
        for workers in (1, 2):
            queue = [
                SimpleNamespace(plan=plan, plan_id=plan, status="pending", scheduled_for=timezone.now())
                for plan in [1, 2, 1]
            ]
            calls = []

            def send(plan, delivery, as_of):
                calls.append(delivery)
                if plan == 2:
                    delivery.status = "accepted"
                return delivery

            self.assertEqual(dispatch(queue, send, workers), queue[:2])
            self.assertEqual(len(calls), 2)
            self.assertEqual({call.plan_id for call in calls}, {1, 2})

    def test_worker_configuration_stays_bounded(self):
        for value, expected in [("1", 1), ("15", 8), ("0", 1), ("mistake", 2)]:
            with patch.dict("os.environ", {"FOS_REPORT_WORKERS": value}):
                self.assertEqual(worker_count(), expected)
