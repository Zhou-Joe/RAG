"""PDF work while the OCR service is down.

A connection failure is the service's fault, not the document's: the file already on disk keeps
its place in the queue. The worker stops offering PDFs until the next attempt is due and then
tries the next one in line, so a service that stays down costs one short attempt per wait, and a
service that comes back is picked up within minutes. A PDF that keeps failing while other PDFs go
through is the document's own problem and fails as before.

The state belongs to the queue worker, the one process holding the ingestion lock.
"""
import threading
import time

from .ocr_models import OVIS, PADDLE

WAITING = "OCR 服务暂时连不上，文件已保留；服务恢复后自动重试"
UNREACHABLE = "Cannot connect to the configured {provider} API"
SERVER_ERROR = "{provider} inference failed (HTTP {status})"
# Include the exact historical Ovis messages for documents already waiting in the queue.
OUTAGE_MARKERS = tuple(marker for name in (OVIS, PADDLE) for marker in (
    UNREACHABLE.format(provider=name), f"{name} inference failed (HTTP 5",
    SERVER_ERROR.format(provider=name, status=429),
))
DOC_PROBLEM = "其他 PDF 能正常识别"
FIRST_WAIT_S = 15
MAX_WAIT_S = 180
BLAME_LIMIT = 3

_lock = threading.Lock()
_until = 0.0     # No PDF is offered before this monotonic instant.
_streak = 0      # Attempts failed in a row.
_tried = set()   # Documents that failed since the round began.
_mark = {}       # Document pk → (successes counted at its previous failure, failures seen while the service worked).
_successes = 0


def waiting():
    return time.monotonic() < _until


def retry_in():
    """Seconds until the next PDF is offered."""
    return max(0, int(_until - time.monotonic()) + 1)


def streak():
    return _streak


def tried():
    return frozenset(_tried)


def failed(pk):
    """Record an attempt that could not reach the service; False once the document is the problem."""
    global _until, _streak
    with _lock:
        _streak += 1
        _until = time.monotonic() + min(FIRST_WAIT_S * 2 ** (_streak - 1), MAX_WAIT_S)
        _tried.add(pk)
        mark, blame = _mark.get(pk, (0, 0))
        if _successes > mark:
            blame += 1
        _mark[pk] = (_successes, blame)
        return blame < BLAME_LIMIT


def succeeded(pk):
    global _streak, _successes
    with _lock:
        _successes += 1
        _streak = 0
        _tried.discard(pk)
        _mark.pop(pk, None)


def new_round():
    """Every waiting PDF has had its turn; the first in line goes again."""
    with _lock:
        _tried.clear()


def forget(pk):
    """A document given up as its own problem leaves the round."""
    with _lock:
        _tried.discard(pk)
        _mark.pop(pk, None)


def reset():
    """A fresh worker, or a test, starts from a clean slate."""
    global _until, _streak, _successes
    with _lock:
        _until, _streak, _successes = 0.0, 0, 0
        _tried.clear()
        _mark.clear()
