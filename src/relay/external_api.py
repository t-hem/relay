"""What external agents connect to (docs/external-agents.md):

- `/mcp`: Relay's tools and instructions over MCP (Streamable HTTP, stateless, JSON answers). They are the
  shim's own definitions, and each call goes through the same `/v1` routes, as the token's owner.
- `/v1/agent`: a WebSocket for being online, wakes and turns, none of which MCP has.
- `/v1/agent/notice`: what Relay would add to a turn that is under way.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
from typing import Any

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import external, shim
from .store import Store, Unauthorized

CONTRACT = 1
BAD_MESSAGE, BAD_TOKEN, REPLACED = 4400, 4401, 4409  # WebSocket close codes
POLL = 1.0

_token: contextvars.ContextVar[str] = contextvars.ContextVar("relay_mcp_token", default="")


def bearer(headers: Any) -> str:
    return (headers.get("authorization") or "").removeprefix("Bearer ").strip()


class InProcess(shim.RelayClient):
    """Calls Relay's own routes without leaving the process, as whoever sent the MCP request."""

    structured = True
    own_disk = False  # this is Relay's machine: a path from the program must never be opened here

    def __init__(self, app: Any):
        super().__init__(external.HARNESS, "http://relay", None)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://relay")

    async def ensure_registered(self) -> str:
        return _token.get()


class McpEndpoint:
    """Checks the token before MCP sees the request, so a bad one is a plain 401."""

    def __init__(self, store: Store, app: Any):
        self.store = store
        # The library's Host check guards servers without authentication; this one needs a token,
        # and is reached under the tailnet's names too.
        self.inner = shim.build_server(InProcess(app)).streamable_http_app(
            stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))

    def running(self) -> Any:
        return self.inner.router.lifespan_context(self.inner)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        request = Request(scope, receive)
        token = bearer(request.headers)
        try:
            await asyncio.to_thread(self.store.authenticate, token)
        except Unauthorized as e:
            await JSONResponse({"error": str(e)}, 401, {"WWW-Authenticate": "Bearer"})(scope, receive, send)
            return
        if request.method != "POST":  # no session to end, and no stream: wakes come over the WebSocket
            await JSONResponse({"error": "use POST"}, 405, {"Allow": "POST"})(scope, receive, send)
            return
        _token.set(token)
        await self.inner(scope, receive, send)


class NewExternal(BaseModel):
    username: str
    application: str = ""
    responsibilities: str = ""


class Connection:
    """One program's WebSocket."""

    def __init__(self, store: Store, ws: WebSocket, pid: str):
        self.store, self.ws, self.pid = store, ws, pid
        self.busy = False
        self.nudge = asyncio.Event()
        self.closed = asyncio.Event()
        self.order = asyncio.Lock()  # a poll that began in a turn mustn't mark it busy after the turn ended

    async def close(self, code: int, reason: str) -> None:
        self.closed.set()  # first: from here on it may take no more wakes
        with contextlib.suppress(RuntimeError):  # it may be gone already
            await self.ws.close(code, reason)

    async def send_wakes(self, resend: dict[str, Any] | None, log: Any) -> None:
        if resend:
            await self.ws.send_json({"type": "wake", **resend})
        while not self.closed.is_set():
            async with self.order:
                out = await asyncio.to_thread(self.store.external_poll, self.pid, self.busy)
            if not out["current"]:
                return
            if out["wake"]:
                await self.ws.send_json({"type": "wake", **out["wake"]})
                await asyncio.to_thread(
                    log.add, "wake", f"external {self.pid}", method="WAKE", status=200,
                    caller=out["senders"][0] if len(out["senders"]) == 1 else None, peer=self.pid, polling=False,
                    request={"recipient": self.pid, "senders": out["senders"], "message_ids": out["wake"]["message_ids"]},
                    response=out["wake"]["text"])
            self.nudge.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.nudge.wait(), POLL)

    async def read(self) -> None:
        while True:
            data = await self.message()
            kind = data.get("type")
            if kind == "wake.received":
                async with self.order:
                    self.busy = True
                    await asyncio.to_thread(self.store.external_received, self.pid, str(data.get("id")))
            elif kind == "turn.started":
                async with self.order:
                    self.busy = True
                    await asyncio.to_thread(self.store.external_turn, self.pid, "start")
            elif kind == "turn.ended":
                async with self.order:
                    self.busy = False
                    await asyncio.to_thread(self.store.external_turn, self.pid, "end")
            else:  # from a newer contract, perhaps: say so and carry on
                await self.ws.send_json({"type": "error", "code": "unknown_type", "message": f"Relay doesn't know the message type {kind!r}."})
            self.nudge.set()

    async def message(self) -> dict[str, Any]:
        try:
            data = json.loads(await self.ws.receive_text())
        except (ValueError, KeyError):  # KeyError: a binary frame
            data = None
        if not isinstance(data, dict):
            await self.ws.send_json({"type": "error", "code": "bad_message", "message": "Every message is one JSON object."})
            await self.close(BAD_MESSAGE, "bad message")
            raise WebSocketDisconnect(BAD_MESSAGE)
        return data


def install(app: FastAPI, store: Store, log: Any) -> McpEndpoint:
    """Adds the routes. The returned endpoint has to be `running()` while the app is."""
    mcp = McpEndpoint(store, app)
    app.router.routes.append(Route("/mcp", endpoint=mcp))
    connections: dict[str, Connection] = {}

    def owner(headers: Any) -> str:
        me = store.authenticate(bearer(headers)).participant_id
        if me is None or store.get_participant(me)["harness"] != external.HARNESS:
            raise Unauthorized("this token doesn't belong to an external agent")
        return me

    @app.websocket("/v1/agent")
    async def agent(ws: WebSocket) -> None:
        try:
            pid = await asyncio.to_thread(owner, ws.headers)
        except Unauthorized as e:
            await ws.send_denial_response(JSONResponse({"error": str(e)}, 401))
            return
        await ws.accept()
        conn = Connection(store, ws, pid)
        try:
            hello = await asyncio.wait_for(conn.message(), 10)
            if hello.get("type") != "hello" or hello.get("contract") != CONTRACT:
                await ws.send_json({"type": "error", "code": "unsupported_contract",
                                    "message": f"The first message has to be hello with contract {CONTRACT}."})
                await conn.close(BAD_MESSAGE, "unsupported contract")
                return
        except (WebSocketDisconnect, TimeoutError):
            await conn.close(BAD_MESSAGE, "no hello")
            return
        old, connections[pid] = connections.get(pid), conn
        if old is not None:
            await old.close(REPLACED, "connected from somewhere else")
        conn.busy = bool(hello.get("busy"))
        jobs: list[asyncio.Task[None]] = []
        try:
            resend = await asyncio.to_thread(store.external_connect, pid, str(hello.get("host") or ""), str(hello.get("model") or ""),
                                             conn.busy, bool(hello.get("resume")))
            await ws.send_json({"type": "ready", "contract": CONTRACT, **await asyncio.to_thread(store.identity, pid)})
            jobs = [asyncio.create_task(conn.read()), asyncio.create_task(conn.send_wakes(resend, log)),
                    asyncio.create_task(conn.closed.wait())]
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                job.result()
            if not conn.closed.is_set():
                await conn.close(BAD_TOKEN, "this agent was removed")
        except (WebSocketDisconnect, RuntimeError):  # RuntimeError: sending on a socket that just closed
            pass
        finally:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if connections.get(pid) is conn:
                del connections[pid]
                await asyncio.to_thread(store.session_end, external.HARNESS, pid)

    @app.post("/v1/agent/notice")
    def notice(request: Request) -> dict[str, Any]:
        return {"text": store.external_notice(owner(request.headers))}

    # -- the operator's settings page ---------------------------------------------------------------

    async def drop(pid: str) -> None:
        if pid in connections:
            await connections[pid].close(BAD_TOKEN, "the token was replaced or removed")

    @app.post("/ui/external")
    def create(body: NewExternal) -> dict[str, Any]:
        return store.create_external(body.username, body.application, body.responsibilities)

    @app.post("/ui/external/{participant_id}/token")
    async def new_token(participant_id: str) -> dict[str, Any]:
        out = await asyncio.to_thread(store.new_external_token, participant_id)
        await drop(participant_id)
        return out

    @app.delete("/ui/external/{participant_id}")
    async def remove(participant_id: str) -> dict[str, Any]:
        await asyncio.to_thread(store.remove_external, participant_id)
        await drop(participant_id)
        return {"ok": True}

    return mcp
