"""Try a user's OpenAI-compatible chat service once per model call, before site inference."""
import asyncio
import json
import time
import httpx

from .personal_services import client, current, failed

# Explicitly forward inference parameters. Client headers and provider-specific
# credentials always belong to the endpoint for which they were configured.
PARAMETERS = frozenset(("messages", "tools", "tool_choice", "parallel_tool_calls", "temperature",
    "top_p", "reasoning_effort", "max_tokens", "max_completion_tokens", "response_format", "stop", "stream",
    "stream_options", "frequency_penalty", "presence_penalty", "seed", "n"))


def request_completion(route, payload, timeout, *, idle_timeout=None, session_id=None):
    body = {k: v for k, v in payload.items() if k in PARAMETERS}
    body["model"] = route.model
    deadline = time.monotonic() + timeout
    with client(route, idle_timeout or timeout) as session:
        headers = {"X-Session-Id": session_id} if session_id else None
        with session.stream("POST", route.base + "/chat/completions", json=body, headers=headers) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes():
                if time.monotonic() > deadline:
                    raise ValueError("Personal model deadline exceeded.")
                data.extend(chunk)
                if len(data) > 16 * 1024 * 1024:
                    raise ValueError("Model response exceeded the limit.")
    if body.get("stream"):
        # Validate before publishing tokens or tool calls. A disconnected personal
        # stream can then be retried without duplicating either in the conversation.
        finished = False
        for line in data.splitlines():
            if line.startswith(b"data:"):
                value = line[5:].strip()
                if value == b"[DONE]":
                    break
                frame = json.loads(value)
                if "error" in frame:
                    raise ValueError("Model stream failed.")
                finished |= any(c.get("finish_reason") for c in frame["choices"])
        if not finished:
            raise ValueError("Incomplete model stream.")
        mime = "text/event-stream"
    else:
        choice = json.loads(data)["choices"][0]
        msg = choice["message"]
        if msg.get("role") != "assistant":
            raise ValueError("Invalid model response.")
        if not (msg.get("content") or msg.get("tool_calls") or msg.get("function_call") or msg.get("refusal")):
            raise ValueError("Empty model response.")
        mime = "application/json"
    return httpx.Response(200, content=bytes(data), headers={"Content-Type": mime})


def try_request(route, raw, timeout, session_id=None):
    if not route:
        return None
    try:
        return request_completion(route, json.loads(raw), timeout, idle_timeout=min(60, timeout / 2), session_id=session_id)
    except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
        failed(route)
        return None


def fallback_run():
    from .answer_tasks import current_run
    run = current_run()
    return run if run and (run.endpoint != run.site[0] or not run.ready.done()) else None


def routing_active():
    # A concurrent tool can construct a new client after the personal route failed,
    # while the turn is still waiting for permission to use the site service.
    return bool(current("llm") or fallback_run())


class ChatTransport(httpx.HTTPTransport):
    def handle_request(self, request):
        if request.url.path.endswith("/chat/completions"):
            reply = try_request(current("llm"), request.read(), request.extensions.get("timeout", {}).get("read") or 120,
                                request.headers.get("X-Session-Id"))
            if reply is not None:
                return reply
            run = fallback_run()
            if run:
                asyncio.run_coroutine_threadsafe(run.admit(run.site), run.loop).result()
        return super().handle_request(request)


class AsyncChatTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        if request.url.path.endswith("/chat/completions"):
            reply = await asyncio.to_thread(try_request, current("llm"), await request.aread(),
                                            request.extensions.get("timeout", {}).get("read") or 120,
                                            request.headers.get("X-Session-Id"))
            if reply is not None:
                return reply
            run = fallback_run()
            if run:
                if asyncio.get_running_loop() is run.loop:
                    await run.admit(run.site)
                else:
                    future = asyncio.run_coroutine_threadsafe(run.admit(run.site), run.loop)
                    await asyncio.wrap_future(future)
        return await super().handle_async_request(request)


class _SizedEventStream(httpx.SyncByteStream):
    def __init__(self, stream, length):
        self.stream = stream
        self.remaining = length

    def __iter__(self):
        # The SDK closes on [DONE]. Let HTTP finish the body before yielding its
        # last bytes so the next turn can reuse this connection.
        last = b""
        for chunk in self.stream:
            self.remaining -= len(chunk)
            if self.remaining == 0:
                last = chunk
            else:
                yield chunk
        if last:
            yield last

    def close(self):
        self.stream.close()


def _finish_sized_events(response):
    size = response.headers.get("Content-Length", "")
    media_type = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    if (media_type == "text/event-stream" and size.isascii() and size.isdecimal()
            and "transfer-encoding" not in response.headers and not response.is_stream_consumed):
        response.stream = _SizedEventStream(response.stream, int(size))


def chat_clients(single_request=False, *, retain_connection=False):
    limits = httpx.Limits(max_keepalive_connections=0) if single_request else httpx.Limits()
    routed = routing_active()
    # A record owns the synchronous client until the last field is saved. Keep an idle
    # connection available while it reads a table or waits for an image inspection.
    pool = {"limits": httpx.Limits(max_keepalive_connections=1, keepalive_expiry=None)} if retain_connection else {}
    return {"http_client": httpx.Client(trust_env=False, follow_redirects=False,
                event_hooks={"response": [_finish_sized_events]} if retain_connection else None, **pool,
                transport=ChatTransport(trust_env=False, **pool) if routed else None),
            "http_async_client": httpx.AsyncClient(trust_env=False, follow_redirects=False, limits=limits,
                transport=AsyncChatTransport(trust_env=False, limits=limits) if routed else None)}
