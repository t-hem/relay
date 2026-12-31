"""The request log behind the web UI's "Requests & responses" page.

Three kinds of entry, in one table (`request_log`):

- in: each request to Relay's API (`/v1/...`, and the operator's changes through `/ui/...`), with
  its caller, status, time taken and both bodies;
- out: each request Relay itself makes, i.e. to this machine's Switchboard;
- wake: each wake handed to a session's transport (relay-bridge, or an external agent's
  WebSocket), with the prompt it gets.

Routine traffic (heartbeats, long-polls that end with nothing, Switchboard inventories that
change nothing) is marked `polling`, hidden by default, and kept for an hour; the rest for a
week. Secrets never enter the log: no headers are stored, and any JSON key that names a
token, secret, password or key has its value replaced.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable

import httpx

from .config import HUMAN_ID

FILES = re.compile(r"^/(v1|ui)/files(/|$)")  # what files hold is never logged, only that they were sent or read
MAX_BODY = 16_000  # characters kept of each body
KEEP_POLLING = 3600.0
KEEP_OTHER = 7 * 86400.0
PRUNE_EVERY = 500  # entries between prunes
SECRET_KEY = re.compile(r"token|secret|password|passwd|authorization|api[_-]?key|cookie", re.IGNORECASE)
# Requests that are not logged at all: the web UI reading its own state, and this log.
SKIP = re.compile(r"^/(ui/(state|events|conversations/\d+/messages|log)|$|favicon|mcp$)")  # an MCP call shows as the /v1 request it makes
POLL_PATHS = {"/v1/heartbeat", "/v1/sessions/turn", "/v1/sessions/heartbeat", "/v1/sessions/wait", "/v1/sessions/inbox",
              "/v1/switchboard/sessions", "/sessions"}


class QuietPolls(logging.Filter):
    """Keeps routine polls that succeeded out of the service's own log (the journal), where they
    were nearly every line, and the web page's own reads, which it repeats at every live update.
    Failed ones stay, and the web UI's request log still has all the polls."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        if record.name == "uvicorn.access":    # client, method, path, HTTP version, status
            method, path, status = str(args[1]), str(args[2]), args[4]
        elif record.name == "httpx":           # method, URL, HTTP version, status, reason
            method, path, status = str(args[0]), httpx.URL(str(args[1])).path, args[3]
        else:
            return True
        path = path.partition("?")[0]
        page_read = method == "GET" and path.startswith("/ui/")
        return not (isinstance(status, int) and status < 400 and (path in POLL_PATHS or page_read))


def quiet_polls() -> None:
    for name in ("uvicorn.access", "httpx"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, QuietPolls) for f in logger.filters):
            logger.addFilter(QuietPolls())


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if SECRET_KEY.search(str(k)) and v not in (None, "") else redact(v))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def body_text(raw: Any) -> str | None:
    """A body as stored: redacted, pretty JSON when it parses, cut to MAX_BODY."""
    if raw in (None, b"", ""):
        return None
    if isinstance(raw, (dict, list)):
        raw = json.dumps(raw)
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    try:
        text = json.dumps(redact(json.loads(text)), indent=2, ensure_ascii=False)
    except ValueError:
        pass
    return text if len(text) <= MAX_BODY else text[:MAX_BODY] + f"\n… ({len(text) - MAX_BODY} more characters)"


def is_polling(path: str, status: int | None, response: str | None) -> bool:
    """Routine traffic: a poll whose answer carries nothing new."""
    if path not in POLL_PATHS or (status or 0) >= 400:
        return False
    try:
        data = json.loads(response) if response else None
    except ValueError:
        return True
    if isinstance(data, dict):
        if data.get("wake") or data.get("context") or data.get("changed"):
            return False
    return True


class RequestLog:
    def __init__(self, store: Any):
        self.store = store
        self._since_prune = 0

    def add(self, direction: str, path: str, *, method: str = "", status: int | None = None,
            duration_ms: float | None = None, caller: str | None = None, peer: str | None = None,
            request: Any = None, response: Any = None, polling: bool | None = None) -> None:
        req, resp = body_text(request), body_text(response)
        if polling is None:
            polling = is_polling(path, status, resp)
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO request_log (at, direction, method, path, status, duration_ms, caller, peer, polling,"
                " request, response) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (time.time(), direction, method, path, status, duration_ms, caller, peer, int(polling), req, resp),
            )
            self._since_prune += 1
            if self._since_prune >= PRUNE_EVERY:
                self._since_prune = 0
                now = time.time()
                c.execute("DELETE FROM request_log WHERE (polling = 1 AND at < ?) OR at < ?",
                          (now - KEEP_POLLING, now - KEEP_OTHER))

    def entries(self, after: int = 0, before: int | None = None, limit: int = 200, polling: bool = False,
                direction: str | None = None, participant: str | None = None, q: str | None = None) -> dict[str, Any]:
        """Newest first. `after` returns only newer entries (for live updates)."""
        where, args = ["id > ?"], [after]
        if before:
            where.append("id < ?")
            args.append(before)
        if not polling:
            where.append("polling = 0")
        if direction:
            where.append("direction = ?")
            args.append(direction)
        if participant:
            where.append("(caller = ? OR peer = ?)")
            args += [participant, participant]
        if q:
            where.append("(path LIKE ? OR request LIKE ? OR response LIKE ?)")
            args += [f"%{q}%"] * 3
        with self.store.tx() as c:
            rows = c.execute(
                f"SELECT * FROM request_log WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
                (*args, min(max(limit, 1), 1000)),
            ).fetchall()
            newest = c.execute("SELECT COALESCE(MAX(id), 0) FROM request_log").fetchone()[0]
        return {"entries": [dict(r) for r in rows], "newest": newest}


class LogMiddleware:
    """ASGI middleware: one `in` entry per request, with both bodies."""

    def __init__(self, app: Any, log: RequestLog, caller_of: Callable[[str | None], str | None]):
        self.app = app
        self.log = log
        self.caller_of = caller_of

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or SKIP.match(path) or (path.startswith("/ui/") and scope["method"] == "GET"):
            await self.app(scope, receive, send)
            return
        started = time.monotonic()
        private = FILES.match(path) is not None
        request_body = bytearray()
        response_body = bytearray()
        status: list[int] = []

        async def receive_logged() -> dict:
            message = await receive()
            if message["type"] == "http.request" and not private:
                request_body.extend(message.get("body", b""))
            return message

        async def send_logged(message: dict) -> None:
            if message["type"] == "http.response.start":
                status.append(message["status"])
            elif message["type"] == "http.response.body" and not private and len(response_body) < MAX_BODY * 2:
                response_body.extend(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive_logged, send_logged)
        finally:
            import asyncio

            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            auth = headers.get("authorization", "")
            token = auth.removeprefix("Bearer ").strip() or None
            query = scope.get("query_string", b"").decode()
            client = scope.get("client")
            try:
                caller = await asyncio.to_thread(self.caller_of, token) if token else None
                if path.startswith("/ui/"):
                    caller = HUMAN_ID
                await asyncio.to_thread(
                    self.log.add, "in", path + (f"?{query}" if query else ""), method=scope["method"],
                    status=status[0] if status else 500, duration_ms=round((time.monotonic() - started) * 1000, 1),
                    caller=caller, peer=client[0] if client else None,
                    request=bytes(request_body), response=bytes(response_body),
                )
            except Exception:  # the log must never break a request
                pass


class LoggingTransport(httpx.AsyncBaseTransport):
    """Wraps an httpx transport so each request Relay makes is logged as `out`."""

    def __init__(self, log: RequestLog, inner: httpx.AsyncBaseTransport | None = None):
        self.log = log
        self.inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        import asyncio

        started = time.monotonic()
        status: int | None = None
        body = b""
        try:
            response = await self.inner.handle_async_request(request)
            body = await response.aread()
            status = response.status_code
            headers = [(k, v) for k, v in response.headers.items()  # the body is already decoded
                       if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")]
            return httpx.Response(status, headers=headers, content=body, request=request)
        except Exception as e:
            body = f"{type(e).__name__}: {e}".encode()
            raise
        finally:
            try:
                path = request.url.raw_path.decode()
                await asyncio.to_thread(
                    self.log.add, "out", path, method=request.method, status=status,
                    duration_ms=round((time.monotonic() - started) * 1000, 1), peer=request.url.host,
                    request=request.content, response=body,
                )
            except Exception:
                pass

    async def aclose(self) -> None:
        await self.inner.aclose()
