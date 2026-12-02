"""Per-tool timings shared by synchronous retrieval helpers."""
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from time import perf_counter


_active = ContextVar("kb_search_timing", default=None)


@contextmanager
def search_timing(state=None):
    trace = {"documents": 0, "shared_libraries": 0, "stages_ms": Counter()}
    if state is not None:
        from langchain_core.runnables.config import ensure_config
        run_id = getattr(ensure_config().get("callbacks"), "parent_run_id", None)
        if run_id:
            state.setdefault("search_timings", {})[str(run_id)] = trace
    token = _active.set(trace)
    start = perf_counter()
    try:
        yield trace
    finally:
        _active.reset(token)
        trace["total_ms"] = round((perf_counter() - start) * 1000, 1)
        trace["stages_ms"] = {k: round(v, 1) for k, v in trace["stages_ms"].items()}
        logging.getLogger("kb.search.timing").info("kb_search %s", trace)


@contextmanager
def stage(name):
    trace = _active.get()
    if trace is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        trace["stages_ms"][name] += (perf_counter() - start) * 1000


def counts(**values):
    trace = _active.get()
    if trace is not None:
        trace.update(values)
