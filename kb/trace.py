"""What a tracker extraction did, kept in memory: every model call, every tool call and how the run ended.

The monitor window on the tracker page and the queue check (kb/views.py queue_health, behind the door)
read the same runs. Nothing here leaves the process: a restart clears them and only the newest runs are kept.
"""
import threading
import time

_LOCK = threading.Lock()
_RUNS: dict[int, dict] = {}   # run id → run, oldest first
_KEEP = 60                    # runs
_EVENTS = 800                 # steps per run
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
               "started": time.time(), "finished": None, "error": "", "events": []}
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
    run["events"].append({"t": round(time.time(), 3), "kind": kind, **fields})


def finish(error: str = "") -> None:
    run = current()
    if run is not None and run["finished"] is None:
        run["finished"] = time.time()
        run["error"] = str(error or "")[:400]
    _LOCAL.run = None


def model(call, *, label: str, request_bytes: int, max_tokens, timeout, images: int = 0):
    """Runs one model call and keeps what came back: how long it took, why it ended, its tokens, the reply itself."""
    started = time.monotonic()
    step = {"label": (label or "")[:80], "request_bytes": request_bytes, "max_tokens": max_tokens,
            "timeout": timeout, "images": images}
    try:
        reply = call()
    except Exception as exc:
        event("model", **step, seconds=round(time.monotonic() - started, 1), error=f"{type(exc).__name__}: {exc}"[:400])
        raise
    meta = getattr(reply, "response_metadata", None) or {}
    usage = meta.get("token_usage") or {}
    extra = getattr(reply, "additional_kwargs", None) or {}
    reasoning = extra.get("reasoning_content") or extra.get("reasoning") or ""
    event("model", **step, seconds=round(time.monotonic() - started, 1), finish=meta.get("finish_reason"),
          tokens={key: usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens") if key in usage},
          tools=[str(call.get("name")) for call in (getattr(reply, "tool_calls", None) or []) if isinstance(call, dict)],
          reasoning=_head_tail(reasoning if isinstance(reasoning, str) else str(reasoning)),
          reply=_head_tail(_text(getattr(reply, "content", None))))
    return reply


def summary(limit: int = 20) -> list[dict]:
    """The newest runs with their steps, newest first."""
    with _LOCK:
        runs = [(dict(run, events=list(run["events"]))) for run in list(_RUNS.values())[-max(1, limit):]]
    for run in runs:
        run["seconds"] = round((run["finished"] or time.time()) - run["started"], 1)
        run["model_calls"] = sum(1 for step in run["events"] if step["kind"] == "model")
        run["tool_calls"] = sum(1 for step in run["events"] if step["kind"] == "tool")
    return runs[::-1]


def clear() -> None:
    """For tests."""
    with _LOCK:
        _RUNS.clear()
    _LOCAL.run = None
