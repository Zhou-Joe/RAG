"""Collect retrieval failures across the tools of a single answer, including worker threads."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Coverage:
    gaps: set[tuple[str, str]] = field(default_factory=set)
    limits: set[str] = field(default_factory=set)


_current = ContextVar("search_coverage", default=None)


@contextmanager
def track_coverage():
    coverage = Coverage()
    token = _current.set(coverage)
    try:
        yield coverage
    finally:
        _current.reset(token)


def report_gap(lane, *slugs):
    coverage = _current.get()
    if coverage is not None:
        coverage.gaps.update((lane, slug) for slug in slugs)


def report_limit(stage):
    coverage = _current.get()
    if coverage is not None:
        coverage.limits.add(stage)
