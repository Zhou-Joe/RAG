"""Single-process ASGI answer jobs. Subscribers never own generation lifetime.

Message snapshots are durable; process restart does not resume model inference.
"""
import asyncio
import contextvars
import json
import logging
import time
from collections import deque
from weakref import WeakKeyDictionary
from asgiref.sync import sync_to_async

_runs = {}
_lanes = WeakKeyDictionary()
_current_run = contextvars.ContextVar("answer_run", default=None)
ACTIVE = ('queued', 'running')


def endpoint_key(url):
    import httpx
    from .config import normalize_openai_base_url
    try:
        return str(httpx.URL(normalize_openai_base_url(url))).rstrip("/")
    except (httpx.InvalidURL, ValueError):
        return url  # The existing model endpoint validator reports configuration errors.


def service_limits(site):
    """Resolve the selected service and its fallback while still in the sync request."""
    from django.conf import settings
    from .personal_services import current
    from .models import ConfigPreset
    default = (endpoint_key(site.get("base_url") or settings.LLM_BASE_URL or ""), site.get("concurrency") or settings.LLM_MAX_CONCURRENT_ANSWERS)
    personal = current("llm")
    if not personal or endpoint_key(personal.base) == default[0]:
        return default, default
    key = endpoint_key(personal.base)
    presets = ConfigPreset.objects.filter(category="llm").order_by("-updated_at", "-pk").values_list(
        "data__llm_base_url", "data__llm_concurrency")
    limit = next((n for url, n in presets if url and endpoint_key(url) == key and type(n) is int and n > 0),
                 settings.LLM_MAX_CONCURRENT_ANSWERS)
    return (key, limit), default


class AnswerLane:
    """All changes happen on the ASGI loop. Existing turns finish when a limit is reduced."""
    def __init__(self):
        self.active = set()
        self.waiting = deque()

    def refresh(self, limit):
        self.limit = limit
        while self.waiting and len(self.active) < limit:
            run = self.waiting.popleft()
            self.active.add(run)
            run.update_queue(None)
            run.ready.set_result(None)
        for ahead, run in enumerate(self.waiting, start=len(self.active)):
            run.update_queue(ahead)


class AnswerRun:
    def __init__(self, answer_id, site):
        self.site = site
        self.loop = asyncio.get_running_loop()
        self.endpoint = None
        self.ready = None
        self.ahead = None
        self.started_at = time.monotonic()
        self.answer_id = answer_id
        self.frames = deque(maxlen=4096)
        self.sequence = 0
        self.changed = asyncio.Event()
        self.finished = False
        self.stopped = False
        self.progress = {'stage': '正在准备回答', 'elapsed': 0}
        self.task = None

    def update_queue(self, ahead):
        if ahead == self.ahead:
            return
        self.ahead = ahead
        stage = "正在准备回答" if ahead is None else f"排队中，前方有 {ahead} 个回答"
        progress = {"stage": stage, "elapsed": int(time.monotonic() - self.started_at)}
        if ahead is not None:
            progress["queue_ahead"] = ahead
        self.emit("event: heartbeat\ndata: " + json.dumps(progress, ensure_ascii=False) + "\n\n")

    def release(self):
        if self.endpoint is None:
            return
        lanes = _lanes[self.loop]
        lane = lanes[self.endpoint]
        if self in lane.active:
            lane.active.remove(self)
        else:
            lane.waiting.remove(self)
            self.ready.cancel()
        lane.refresh(lane.limit)
        if not lane.active and not lane.waiting:
            del lanes[self.endpoint]
        self.endpoint = None

    async def admit(self, service):
        if self.finished or self.stopped:
            raise asyncio.CancelledError
        key, limit = service
        if self.endpoint != key:
            self.release()
            self.endpoint = key
            lanes = _lanes.setdefault(self.loop, {})
            if key not in lanes:
                lanes[key] = AnswerLane()
            lane = lanes[key]
            self.ready = self.loop.create_future()
            lane.waiting.append(self)
            lane.refresh(limit)
        await asyncio.shield(self.ready)

    def emit(self, frame):
        if self.ahead is not None and frame.startswith("event: heartbeat") and '"queue_ahead"' not in frame:
            return  # Model heartbeats can arrive while a personal service is falling back.
        self.frames.append((self.sequence, frame))
        self.sequence += 1
        self.changed.set()
        if frame.startswith('event: heartbeat\n'):
            self.progress = json.loads(frame.split('data: ', 1)[1])

    def status(self):
        progress = dict(self.progress)
        if "queue_ahead" in progress:
            progress["elapsed"] = int(time.monotonic() - self.started_at)
        return progress

    async def subscribe(self):
        cursor = 0
        while True:
            self.changed.clear()
            if self.frames and cursor < self.frames[0][0]:
                yield 'event: error\ndata: {"message":"页面接收落后，请重新打开会话恢复已保存内容。"}\n\n'
                return
            for sequence, frame in list(self.frames):
                if sequence >= cursor:
                    cursor = sequence + 1
                    yield frame
            if self.finished:
                return
            try:
                await asyncio.wait_for(self.changed.wait(), timeout=10)
            except asyncio.TimeoutError:
                yield 'event: heartbeat\ndata: ' + json.dumps(self.status(), ensure_ascii=False) + '\n\n'


def current_run():
    return _current_run.get()


def start(answer_id, source_factory, services):
    primary, site = services
    run = AnswerRun(answer_id, site)
    _runs[answer_id] = run

    async def update(**fields):
        from .models import Message
        await sync_to_async(lambda: Message.objects.filter(pk=answer_id).update(**fields))()

    async def produce():
        try:
            await run.admit(primary)
            await update(completion_status='running')
            from contextlib import aclosing
            async with aclosing(source_factory()) as source:
                async for frame in source:
                    run.emit(frame)
        except asyncio.CancelledError:
            run.emit('event: error\ndata: ' + json.dumps({'message': '已按要求停止回答。' if run.stopped else '回答服务已关闭，请重试。'}, ensure_ascii=False) + '\n\n')
            await update(completion_status='incomplete', failure_reason='已按要求停止回答。' if run.stopped else '回答服务已关闭，请重试。')
        except Exception:
            logging.getLogger(__name__).exception('Background answer failed id=%s', answer_id)
            await update(completion_status='incomplete', failure_reason='后台回答失败，请重试。')
            run.emit('event: error\ndata: {"message":"后台回答失败，请重试。"}\n\n')
        finally:
            run.finished = True
            run.release()
            run.emit('event: done\ndata: {}\n\n')
            _runs.pop(answer_id, None)

    # Do not inherit the HTTP request's ThreadSensitiveContext: it closes its
    # executor when the browser disconnects while this task still needs SQLite.
    from .personal_services import snapshot, use_routes
    routes = snapshot()
    async def run_for_user():
        token = _current_run.set(run)
        try:
            with use_routes(routes):
                if primary[0] == site[0]:
                    await produce()
                else:
                    # A synchronous personal model call may wait for a fallback slot.
                    # Give that turn its own ORM thread so other answers can finish.
                    from asgiref.sync import ThreadSensitiveContext
                    from django.db import connections
                    async with ThreadSensitiveContext():
                        try:
                            await produce()
                        finally:
                            await sync_to_async(connections.close_all)()
        finally:
            _current_run.reset(token)
    run.task = asyncio.create_task(run_for_user(), context=contextvars.Context())
    return run


def stop(answer_id):
    run = _runs.get(answer_id)
    if not run or run.finished:
        return False
    if run.stopped:
        return True
    run.stopped = True
    run.task.get_loop().call_soon_threadsafe(run.task.cancel)
    return True


def state(answer_id):
    run = _runs.get(answer_id)
    return run.status() if run and not run.finished else None


def reconcile(messages):
    """Mark interrupted jobs after process restart, never pretend they are busy."""
    from .models import Message
    from django.utils import timezone
    for message in messages:
        if message.completion_status in ACTIVE and state(message.pk) is None and (timezone.now() - message.created_at).total_seconds() > 10:
            Message.objects.filter(pk=message.pk, completion_status__in=ACTIVE).update(
                completion_status='incomplete', failure_reason='回答服务已重启，任务未能完成，请重试。')
