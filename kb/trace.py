"""What a tracker extraction did, kept in memory: every model call, every tool call and how the run ended.

The tracker call-history page and the queue check (kb/views.py queue_health, behind the door)
read the same runs. Nothing here leaves the process: a restart clears them and only the newest runs are kept.
"""
import threading
import time

_LOCK = threading.Lock()
_RUNS: dict[int, dict] = {}   # run id → run, oldest first
_KEEP = 60                    # runs
_EVENTS = 2500                # steps per run
_HEAD, _TAIL = 700, 300       # characters of a reply that are kept
_LOCAL = threading.local()
_next = 0


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(block.get("text") or "") for block in content if isinstance(block, dict))
    return "" if content is None else str(content)


def _head_tail(text: str) -> dict:
    text = text or ""
    return {"chars": len(text), "head": text[:_HEAD], "tail": text[-_TAIL:] if len(text) > _HEAD else ""}


def start(kind: str, name: str, **identity) -> None:
    """Begins the run of the current thread. One still open there is closed first."""
    finish("被同一线程的新一次抽取取代")
    global _next
    with _LOCK:
        _next += 1
        run = {"id": _next, "kind": kind, "name": (name or "")[:160], **identity, "thread": threading.get_ident(),
               "started": time.time(), "finished": None, "error": "", "events": [], "model_calls":0, "tool_calls":0}
        _RUNS[run["id"]] = run
        while len(_RUNS) > _KEEP:
            del _RUNS[next(iter(_RUNS))]
    _LOCAL.run = run


def current() -> dict | None:
    return getattr(_LOCAL, "run", None)


def event(kind: str, **fields) -> None:
    """Adds one step to the run of the current thread. A step outside any run is not kept."""
    run = current()
    if run is None or run["finished"] is not None or len(run["events"]) >= _EVENTS:
        return
    with _LOCK:
        run["events"].append({"t": round(time.time(), 3), "kind": kind, **fields})
        if kind in ("model", "tool"): run[kind + "_calls"] += 1


def finish(error: str = "") -> None:
    run = current()
    if run is not None and run["finished"] is None:
        with _LOCK:
            run["finished"] = time.time()
            run["error"] = str(error or "")[:400]
    _LOCAL.run = None


def token_usage(reply):
    """Some streamed Chat Completions expose usage through LangChain's normalized metadata only."""
    reported = (getattr(reply, "response_metadata", None) or {}).get("token_usage") or {}
    normalized = getattr(reply, "usage_metadata", None) or {}
    counts = {}
    for key, other in (("prompt_tokens","input_tokens"),("completion_tokens","output_tokens"),("total_tokens","total_tokens")):
        n = reported.get(key, normalized.get(other))
        if isinstance(n, int): counts[key] = n
    cached = (reported.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached is None: cached = (normalized.get("input_token_details") or {}).get("cache_read")
    if isinstance(cached, int): counts["cached_tokens"] = cached
    return counts


def model(call, *, label: str, request_bytes: int, max_tokens, timeout, images: int = 0):
    """Runs one model call and keeps what came back: how long it took, why it ended, its tokens, the reply itself."""
    started = time.monotonic()
    step = {"label": (label or "")[:80], "started":time.time(), "request_bytes": request_bytes, "max_tokens": max_tokens,
            "timeout": timeout, "images": images}
    try:
        reply = call()
    except Exception as exc:
        event("model", **step, seconds=round(time.monotonic() - started, 1), error=f"{type(exc).__name__}: {exc}"[:400])
        raise
    meta = getattr(reply, "response_metadata", None) or {}
    extra = getattr(reply, "additional_kwargs", None) or {}
    reasoning = extra.get("reasoning_content") or extra.get("reasoning") or ""
    event("model", **step, seconds=round(time.monotonic() - started, 1), finish=meta.get("finish_reason"),
          tokens=token_usage(reply),
          tools=[str(call.get("name")) for call in (getattr(reply, "tool_calls", None) or []) if isinstance(call, dict)],
          reasoning=_head_tail(reasoning if isinstance(reasoning, str) else str(reasoning)),
          reply=_head_tail(_text(getattr(reply, "content", None))))
    return reply


def _latest(limit, tracker):
    return [r for r in reversed(_RUNS.values()) if tracker is None or r.get("tracker") == tracker][:max(1, limit)]


def _header(run):
    return {**{k:v for k,v in run.items() if k != "events"},
            "seconds":round((run["finished"] or time.time()) - run["started"], 1)}


def summary(limit: int = 20, *, tracker=None) -> list[dict]:
    """The newest matching runs with their steps, newest first."""
    with _LOCK:
        return [dict(_header(run), events=list(run["events"])) for run in _latest(limit,tracker)]


def history(tracker, run_id, after, started):
    """Poll only the selected run's new events. Check its start as IDs restart with the worker."""
    with _LOCK:
        runs = _latest(_KEEP,tracker)
        current = next((r for r in runs if r["id"] == run_id), runs[0] if runs else None)
        start = (after if current and current["id"] == run_id and current["started"] == started
                 and 0 <= after <= len(current["events"]) else 0)
        return {"runs":[_header(r) for r in runs], "selected":current["id"] if current else None,
                "offset":start, "events":list(current["events"][start:]) if current else []}


def clear() -> None:
    """For tests."""
    with _LOCK:
        _RUNS.clear()
    _LOCAL.run = None
