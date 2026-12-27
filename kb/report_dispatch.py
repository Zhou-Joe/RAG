"""Run independent report plans concurrently, preserving occurrence order within a plan."""

from concurrent.futures import ThreadPoolExecutor
from logging import getLogger
import os

from django.db import connections
from django.utils import timezone


logger = getLogger(__name__)


def worker_count():
    try:
        return min(8, max(1, int(os.getenv("FOS_REPORT_WORKERS", "2"))))
    except ValueError:
        return 2


def dispatch(queue, send, workers):
    if not queue:
        return []
    groups = {}
    results = [None] * len(queue)
    for index, delivery in enumerate(queue):
        groups.setdefault(delivery.plan_id, []).append((index, delivery))
    workers = min(8, len(groups), max(1, workers))
    waits = [0.0] * len(queue)

    def run(entries):
        for index, delivery in entries:
            waits[index] = max(0.0, (timezone.now() - delivery.scheduled_for).total_seconds())
            result = send(delivery.plan, delivery=delivery, as_of=delivery.scheduled_for)
            results[index] = result
            if result is None or result.status == "pending":
                # Another worker has the next occurrence. Leave this plan in the queue.
                return

    def threaded(entries):
        try:
            run(entries)
        finally:
            connections.close_all()

    if workers == 1:
        # Keep the inline path for one-shot commands and database transactions.
        for entries in groups.values():
            run(entries)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="report") as pool:
            list(pool.map(threaded, groups.values()))
    logger.info(
        "Report scheduler plans=%d queued=%d workers=%d max_lag_s=%.1f",
        len(groups),
        len(queue),
        workers,
        max(waits),
    )
    return [result for result in results if result is not None]
