"""How long requests take inside the app, for the queue check behind the door.

A page that is slow for a signed-in user cannot be timed from outside: the door's MyID sign-in is the only way in.
Each request keeps its method, its path, how long the app worked on it and how much of that was the database.
No query values, form data or session content are kept.
"""
import re
import threading
import time
from collections import OrderedDict, deque

SLOW_MS = 1500
LITERAL = re.compile(r"'[^']*'")
SKIP = ("/health/queue/",)
# A download token or a one-time key follows these; the segment after them is not shown.
_AFTER = {"files", "download", "upload", "record", "retry"}

_LOCK = threading.Lock()
_RECENT = deque(maxlen=120)
_SLOW = deque(maxlen=60)
_PATHS = OrderedDict()
_PATH_LIMIT = 400
_SAMPLE = 300


def shown_path(path):
    parts = []
    for part in path.split("/"):
        parts.append("…" if parts and parts[-1] in _AFTER else part[:60])
    return "/".join(parts)[:200]


class Queries:
    """Measures every statement of one request on the connection of its thread; keeps the slowest three."""

    def __init__(self):
        self.count, self.ms, self.slowest = 0, 0.0, []

    def __call__(self, execute, sql, params, many, context):
        started = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            spent = (time.perf_counter() - started) * 1000
            self.count += 1
            self.ms += spent
            self.slowest = sorted(self.slowest + [(spent, sql)], key=lambda item: item[0], reverse=True)[:3]


class RequestTiming:
    """First in the chain, so the time covers the middlewares and the view up to where the response starts."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.db import connection

        queries = Queries()
        started = time.perf_counter()
        response = None
        try:
            with connection.execute_wrapper(queries):
                response = self.get_response(request)
            return response
        finally:
            keep(request, response, queries, started)


def keep(request, response, queries, started):
    """Called after every request. Nothing here may break the response, so any failure is dropped."""
    try:
        path = request.path_info
        if path.startswith(SKIP):
            return
        ms = (time.perf_counter() - started) * 1000
        user = getattr(request, "user", None)
        signed_in = bool(user is not None and user.is_authenticated)
        if not signed_in and ms < SLOW_MS:
            return
        entry = {"t": round(time.time(), 3), "method": request.method, "path": shown_path(path),
                 "params": sorted(request.GET.keys())[:8],
                 "status": getattr(response, "status_code", None),
                 "user": user.pk if signed_in else None,
                 "ms": round(ms), "db_ms": round(queries.ms), "queries": queries.count}
        if ms >= SLOW_MS:
            entry["slow_sql"] = [{"ms": round(spent), "sql": " ".join(LITERAL.sub("'…'", sql).split())[:300]}
                                 for spent, sql in queries.slowest]
        with _LOCK:
            _RECENT.appendleft(entry)
            if "slow_sql" in entry:
                _SLOW.appendleft(entry)
            key = (entry["method"], entry["path"])
            stats = _PATHS.get(key)
            if stats is None:
                if len(_PATHS) >= _PATH_LIMIT:
                    _PATHS.popitem(last=False)
                stats = _PATHS[key] = {"n": 0, "max": 0, "samples": deque(maxlen=_SAMPLE)}
            stats["n"] += 1
            stats["max"] = max(stats["max"], entry["ms"])
            stats["samples"].append((entry["ms"], entry["db_ms"]))
    except Exception:  # noqa: BLE001 —— 计时只是旁观，不能影响响应
        pass


def report():
    """For the queue check: the slowest addresses, the slow requests, and what came in last."""
    with _LOCK:
        paths = []
        for (method, path), stats in _PATHS.items():
            samples = sorted(ms for ms, _ in stats["samples"])
            if not samples:
                continue
            paths.append({"method": method, "path": path, "n": stats["n"], "last_n": len(samples),
                          "median_ms": samples[len(samples) // 2],
                          "p90_ms": samples[min(len(samples) - 1, int(len(samples) * 0.9))],
                          "max_ms": stats["max"],
                          "db_ms": round(sum(db for _, db in stats["samples"]) / len(samples))})
        paths.sort(key=lambda item: item["median_ms"], reverse=True)
        return {"threshold_ms": SLOW_MS, "slow": list(_SLOW), "recent": list(_RECENT), "paths": paths[:40]}


def clear():
    with _LOCK:
        _RECENT.clear()
        _SLOW.clear()
        _PATHS.clear()
