"""Small, best-effort container startup records. Usable before Django or SQLite opens."""
import atexit
import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path


KEEP = 12
STAGES = {
    "finalize_restore": "检查数据恢复",
    "migrate": "数据库迁移",
    "ensure_admin": "初始化管理员",
    "web": "启动网页服务",
    "serving": "网页服务已响应",
}
_health_at = 0
_responded = threading.Event()
_lock = threading.Lock()
_finished = False


def _folder():
    return Path(os.environ["FOS_DATA_DIR"]) / "service-starts"


def _record_path():
    key = os.environ.get("FOS_BOOT_ID", "")
    if os.environ.get("FOS_DATA_DIR") and re.fullmatch("[0-9a-f]{32}", key):
        return _folder() / (key + ".json")


def _number(path):
    try:
        value = int(path.read_text(encoding="ascii").strip())
        return value if 0 <= value < 2**60 else None
    except (OSError, ValueError):
        return None


def _memory(root=Path("/sys/fs/cgroup")):
    """Use kernel counters for the container, which also includes the scheduler and bots."""
    if (root / "memory.current").is_file():
        keys = ("memory.current", "memory.peak", "memory.max")
    else:
        root = root / "memory"
        keys = ("memory.usage_in_bytes", "memory.max_usage_in_bytes", "memory.limit_in_bytes")
    used, peak, limit = (_number(root / key) for key in keys)
    values = {"used": used, "peak": peak if peak is not None else used, "limit": limit}
    try:
        for line in (root / "memory.events").read_text(encoding="ascii").splitlines():
            if line.startswith("oom_kill "):
                values["oom"] = int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return {key: value for key, value in values.items() if value is not None}


def _read(path):
    try:
        if not path.is_symlink() and path.stat().st_size <= 4096:
            state = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(state, dict):
                return state
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _files(folder):
    return (p for p in folder.glob("*.json") if re.fullmatch("[0-9a-f]{32}", p.stem))


def mark(stage=None, *, code=None, ending=None):
    """A failed diagnostic write must never terminate a service or mask its exit code."""
    global _finished
    path = _record_path()
    if not path:
        return
    try:
        with _lock:
            if _finished:
                return
            path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
            now = int(time.time())
            state = _read(path)
            mem = _memory()
            if not state:
                state = {"started": now, "initial_oom": mem.get("oom")}
            if stage:
                state["stage"] = stage
            if code is not None:
                state["exit_code"] = code
            if ending:
                state["ending"] = ending
                _finished = True
            if _health_at:
                state.update(stage="serving", health=_health_at)
            state["seen"] = now
            state["peak"] = max(state.get("peak", 0), mem.get("peak", 0))
            if "limit" in mem:
                state["limit"] = mem["limit"]
            if "oom" in mem and state.get("initial_oom") is not None:
                state["kills"] = max(0, mem["oom"] - state["initial_oom"])
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            tmp.replace(path)
            if stage == "finalize_restore":
                files = sorted(_files(path.parent), key=lambda f: f.stat().st_mtime_ns, reverse=True)
                for old in files[KEEP:]:
                    old.unlink(missing_ok=True)
    except Exception:
        print("EnGenie: startup history unavailable", file=sys.stderr)


def health(request):
    from django.http import HttpResponse

    global _health_at
    _health_at = int(time.time())
    _responded.set()
    return HttpResponse("ok", content_type="text/plain")


def watch():
    """Keep file I/O out of the HTTP probe and leave Daphne in charge of signals."""
    if not _record_path():
        return

    def sample():
        _responded.wait(timeout=30)
        while not _finished:
            mark()
            time.sleep(30)

    atexit.register(mark, ending="cleanup")
    try:
        threading.Thread(target=sample, name="service-history", daemon=True).start()
    except RuntimeError:
        print("EnGenie: startup sampling unavailable", file=sys.stderr)


def history():
    """Only the staff dashboard reads these fields. Never return arbitrary stored strings."""
    current = _record_path()
    if not current:
        return []
    rows = []
    try:
        for path in _files(current.parent):
            record = _read(path)
            start, seen, stage = (record.get(k) for k in ("started", "seen", "stage"))
            if not (type(start) is int and type(seen) is int and 0 < start <= seen < 2**34
                    and isinstance(stage, str) and stage in STAGES):
                continue

            def number(key):
                value = record.get(key)
                return value if type(value) is int and 0 <= value < 2**60 else None

            active = path == current
            code = number("exit_code")
            if active:
                result = "当前运行"
            elif record.get("ending") == "restore":
                result = "恢复数据后重启"
            elif code is not None:
                result = "启动失败"
            elif record.get("ending") == "cleanup":
                result = "已执行退出清理"
            else:
                result = "未记录退出原因"
            health_at = number("health")
            if active and _health_at:
                health_at = _health_at
                stage = "serving"
            seconds = max(0, (int(time.time()) if active else seen) - start)
            hours, remainder = divmod(seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            rows.append({
                "start": datetime.fromtimestamp(start, timezone.utc), "current": active,
                "duration": f"{hours:02}:{minutes:02}:{seconds:02}", "stage": STAGES[stage],
                "health": datetime.fromtimestamp(health_at, timezone.utc)
                if health_at and start <= health_at < 2**34 else None,
                "result": result, "code": code, "peak": number("peak"),
                "limit": number("limit"), "kills": number("kills"),
            })
    except OSError:
        return []
    return sorted(rows, key=lambda row: (row["current"], row["start"]), reverse=True)[:KEEP]


if __name__ == "__main__":
    step = sys.argv[1]
    if step == "begin":
        print(uuid.uuid4().hex)
    elif step in STAGES:
        mark(step, code=int(sys.argv[2]) if len(sys.argv) > 2 else None)
