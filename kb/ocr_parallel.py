"""Bound OCR inference across documents in this process, including personal routes."""
from collections import Counter
from contextlib import contextmanager
from threading import Condition

DEFAULT_CONCURRENCY = 4
MAX_CONCURRENCY = 8

_condition = Condition()
_active = Counter()


@contextmanager
def request_slot(endpoint, limit):
    # The ingestion queue normally has one parser. Interactive requests and
    # additional documents using that same service share its capacity.
    with _condition:
        _condition.wait_for(lambda: _active[endpoint] < limit and sum(_active.values()) < MAX_CONCURRENCY)
        _active[endpoint] += 1
    try:
        yield
    finally:
        with _condition:
            _active[endpoint] -= 1
            if not _active[endpoint]:
                del _active[endpoint]
            _condition.notify_all()
