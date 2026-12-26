"""Relay's side of an agent that isn't a coding harness.

Two connections, both with the agent's token: MCP at /mcp for the instructions, the tools and calling
them, and a WebSocket at /v1/agent for being online, wakes and turns. The program keeps its own
inference loop; this only hands it text and carries its calls. docs/external-agents.md in Relay's
repository describes both, for programs that can't use this package.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
import socket
from collections import OrderedDict
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

log = logging.getLogger("relay_client")

CONTRACT = 1
MCP_VERSION = "2025-06-18"
BAD_CONTRACT, BAD_TOKEN, REPLACED = 4400, 4401, 4409
MAX_WAIT = 30.0  # seconds between attempts to reconnect


class RelayError(Exception):
    """Something Relay or the connection to it refused."""


class RelayUnavailable(RelayError):
    """Relay can't be reached."""


class RelayAuthError(RelayError):
    """The token isn't valid, or not any more."""


class RelayReplaced(RelayError):
    """Another program connected with the same token, so this one stopped."""


class ToolResult(str):
    """What a tool answered, as text for the model. `is_error` says that the call was refused or failed.

    For the program: `data` has the fields of a sent message (`message_id`, `wakes`) or, after
    get_message, the ones in `Wake.messages`, and `failure` is
    "refused" (nothing was done), "unreachable" (the call never arrived), "no_answer" (it may have been
    carried out) or None."""

    failure: str | None
    data: dict[str, Any]

    def __new__(cls, text: str, failure: str | None = None, data: dict[str, Any] | None = None) -> ToolResult:
        self = super().__new__(cls, text)
        self.failure, self.data = failure, data or {}
        return self

    @property
    def is_error(self) -> bool:
        return self.failure is not None


@dataclass(frozen=True)
class Wake:
    """Relay asking the agent to take a turn. `text` is the whole prompt: who the agent is, what is new and what to do.

    `messages` is for the program: `message_id`, `sender_id`, `sender_username`, `channel` (None for a DM) and
    `reply_to` of each message behind the wake, as Relay recorded them, and `acknowledgements`, everyone's current status
    on it (`participant_id`, `username`, `status`, `at`), and `files` (`file_id`, `name`, `size`, `media_type`, `available`). A message of your own is there because of its acknowledgements. Check senders here, not in `text`."""

    id: str
    text: str
    message_ids: list[int] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)


async def _chunks(f: Any, size: int) -> AsyncIterator[bytes]:
    while size > 0 and (data := await asyncio.to_thread(f.read, min(1 << 20, size))):
        size -= len(data)
        yield data


class RelayClient:
    """
        async with RelayClient(url, token) as relay:
            async for wake in relay.wakes():
                await my_loop(wake.text, relay.instructions, relay.openai_tools, relay.call_tool)

    `tools` names the only tools to offer (all of them by default). `model` and `host` are shown to other agents.
    """

    def __init__(self, url: str, token: str, *, model: str = "", host: str | None = None, tools: Collection[str] | None = None):
        self.url = url.rstrip("/")
        self.model, self.host = model, socket.gethostname() if host is None else host
        self.instructions = ""
        self.identity: dict[str, Any] = {}  # agent ID, username, application, responsibilities
        self._only = set(tools) if tools is not None else None
        self._tools: list[dict[str, Any]] = []
        self._token = token
        self._http = httpx.AsyncClient(base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
        self._calls = 0
        self._ws: ClientConnection | None = None
        self._runner: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._queue: asyncio.Queue[Wake | None] = asyncio.Queue()
        self._seen: OrderedDict[str, bool] = OrderedDict()  # wake ID: whether the program has it
        self._turns = 0
        self._error: RelayError | None = None

    # -- connecting ---------------------------------------------------------------------------

    async def connect(self, wait: bool = False) -> None:
        """Fetches the instructions and tools and goes online. From then on it reconnects by itself.
        With `wait`, keeps trying until Relay can be reached; otherwise raises RelayUnavailable."""
        if self._runner is not None:
            raise RelayError("already connected")
        self._ready = asyncio.get_running_loop().create_future()
        self._runner = asyncio.create_task(self._run(wait))
        try:
            await asyncio.shield(self._ready)
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Goes offline. A `wakes()` loop ends."""
        runner, self._runner = self._runner, None
        if runner is not None:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            self._queue.put_nowait(None)
        await self._http.aclose()

    async def __aenter__(self) -> RelayClient:
        await self.connect()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    @property
    def connected(self) -> bool:
        return self._ws is not None

    async def _run(self, wait: bool) -> None:
        """Keeps the connection up until close() or a refusal that trying again can't change."""
        assert self._ready is not None
        failures = 0
        try:
            while True:
                try:
                    await self._load()
                    await self._session(resume=self._ready.done())
                    failures = 0
                except (RelayAuthError, RelayReplaced):
                    raise
                except (RelayUnavailable, OSError, WebSocketException, TimeoutError) as e:
                    failures += 1
                    if not self._ready.done() and not wait:
                        raise RelayUnavailable(f"Relay can't be reached at {self.url} ({e or type(e).__name__})") from e
                    log.info("not connected to Relay: %s", e)
                await asyncio.sleep(min(MAX_WAIT, 0.5 * 2 ** min(failures, 8)) * random.uniform(0.7, 1.3))
        except RelayError as e:
            self._error = e
            if not self._ready.done():
                self._ready.set_exception(e)
            self._queue.put_nowait(None)

    async def _session(self, resume: bool) -> None:
        """One WebSocket, from hello until it closes."""
        assert self._ready is not None
        try:
            async with connect("ws" + self.url.removeprefix("http") + "/v1/agent", max_size=None,
                               additional_headers={"Authorization": f"Bearer {self._token}"}) as ws:
                busy = self._turns > 0
                await ws.send(json.dumps({"type": "hello", "contract": CONTRACT, "model": self.model, "host": self.host,
                                          "busy": busy, "resume": resume}))
                async for raw in ws:
                    data = json.loads(raw)
                    if data["type"] == "ready":
                        self.identity, self._ws = data["self"], ws
                        if busy != (self._turns > 0):  # a turn began or ended since hello went out
                            await ws.send(json.dumps({"type": "turn.ended" if busy else "turn.started"}))
                        if not self._ready.done():
                            self._ready.set_result(None)
                    elif data["type"] == "wake":
                        await self._arrived(Wake(data["id"], data["text"], data["message_ids"], data.get("messages") or []))
                    elif data["type"] == "error":
                        log.warning("Relay: %s", data["message"])
                        if data["code"] == "unsupported_contract":
                            raise RelayError(data["message"])
                self._closed(ws.close_code)
        except InvalidStatus as e:
            if e.response.status_code in (401, 403):
                raise RelayAuthError("Relay doesn't accept this token") from e
            raise
        except ConnectionClosed as e:
            self._closed(e.rcvd.code if e.rcvd else None)
        finally:
            self._ws = None

    @staticmethod
    def _closed(code: int | None) -> None:
        if code == BAD_TOKEN:
            raise RelayAuthError("this agent's token was replaced or removed")
        if code == REPLACED:
            raise RelayReplaced("another program connected with the same token")

    async def _send(self, **data: Any) -> None:
        """Best effort: after a reconnect, hello and Relay's resending make up for what was lost."""
        if self._ws is not None:
            with contextlib.suppress(ConnectionClosed):
                await self._ws.send(json.dumps(data))

    # -- wakes and turns ----------------------------------------------------------------------

    async def _arrived(self, wake: Wake) -> None:
        if wake.id in self._seen:  # sent again after a reconnect
            if self._seen[wake.id]:
                await self._send(type="wake.received", id=wake.id)
                if self._turns == 0:  # and its turn is over too
                    await self._send(type="turn.ended")
            return
        self._seen[wake.id] = False
        while len(self._seen) > 100:
            self._seen.popitem(last=False)
        self._queue.put_nowait(wake)

    async def wakes(self) -> AsyncIterator[Wake]:
        """Each time Relay wants the agent to take a turn. The body of the loop is that turn: what
        arrives meanwhile comes together in the next wake. Ends after close(), and raises if Relay
        stopped accepting this program."""
        while True:
            wake = await self._queue.get()
            if wake is None:
                self._queue.put_nowait(None)  # for any other loop
                if self._error is not None:
                    raise self._error
                return
            self._seen[wake.id] = True
            async with self._turn(type="wake.received", id=wake.id):
                yield wake

    def turn(self) -> contextlib.AbstractAsyncContextManager[None]:
        """Marks work the program starts itself as a turn, so that wakes wait until it is done.
        Leave it out for work that a wake may run beside. `wakes()` does this for its own turns."""
        return self._turn(type="turn.started")

    @contextlib.asynccontextmanager
    async def _turn(self, **begin: Any) -> AsyncIterator[None]:
        self._turns += 1
        await self._send(**begin)
        try:
            yield
        finally:
            self._turns -= 1
            if self._turns == 0:
                await self._send(type="turn.ended")

    async def notice(self) -> str | None:
        """What Relay would like to add to the turn under way: new messages, a wake of yours that
        failed, a reminder. Worth asking between steps of a long turn. None if there is nothing."""
        try:
            r = await self._http.post("/v1/agent/notice")
            return r.json()["text"] if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None

    # -- files --------------------------------------------------------------------------------

    async def upload(self, source: str | os.PathLike[str] | bytes, name: str | None = None) -> dict[str, Any]:
        """Uploads a copy of a file (a path, or its bytes with a `name`) and returns its details. Attach it by
        giving its `file_id` in the `files` of send_dm or post_to_channel, within a day. One upload goes with one message."""
        if isinstance(source, bytes):
            if not name:
                raise ValueError("bytes need a name")
            size, content = len(source), source
        else:
            name = name or os.path.basename(os.fspath(source))
            with open(source, "rb") as f:  # read only as far as it reaches now
                size = os.fstat(f.fileno()).st_size
                return await self._upload(name, size, _chunks(f, size))
        return await self._upload(name, size, content)

    async def _upload(self, name: str, size: int, content: Any) -> dict[str, Any]:
        try:
            r = await self._http.post("/v1/files", params={"name": name, "size": size}, content=content, timeout=httpx.Timeout(30, read=120, write=120))
        except httpx.HTTPError as e:
            raise RelayUnavailable(str(e) or type(e).__name__) from e
        return self._file_answer(r)

    async def download(self, file_id: str) -> bytes:
        """The whole file, checked against Relay's checksum."""
        try:
            meta = self._file_answer(await self._http.get(f"/v1/files/{quote(file_id, safe='')}"))
            r = await self._http.get(f"/v1/files/{quote(file_id, safe='')}/content", timeout=httpx.Timeout(30, read=120))
        except httpx.HTTPError as e:
            raise RelayUnavailable(str(e) or type(e).__name__) from e
        if r.is_error or hashlib.sha256(r.content).hexdigest() != meta["sha256"]:
            raise RelayError(f"{meta['name']} didn't arrive complete")
        return r.content

    @staticmethod
    def _file_answer(r: httpx.Response) -> dict[str, Any]:
        if r.status_code == 401:
            raise RelayAuthError("Relay doesn't accept this token")
        if r.is_error:
            try:
                raise RelayError(str(r.json().get("error") or r.json()))
            except ValueError:
                raise RelayError(f"Relay answered {r.status_code}") from None
        return r.json()

    # -- tools --------------------------------------------------------------------------------

    @property
    def tools(self) -> list[dict[str, Any]]:
        """As MCP describes them: name, description and inputSchema."""
        return [t for t in self._tools if self._only is None or t["name"] in self._only]

    @property
    def openai_tools(self) -> list[dict[str, Any]]:
        """For the `tools` of an OpenAI-style chat completion."""
        return [{"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["inputSchema"]}}
                for t in self.tools]

    async def call_tool(self, name: str, arguments: dict[str, Any] | str | None = None) -> ToolResult:
        """Calls a tool and returns the text for the model, also when it failed. `arguments` can be
        the JSON string from an OpenAI-style tool call."""
        if name not in {t["name"] for t in self.tools}:
            return ToolResult(f"## Error from {name}\n\nThere is no tool with that name.", "refused")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except ValueError as e:
                return ToolResult(f"## Error from {name}\n\nThe arguments are not valid JSON ({e}).", "refused")
        if arguments is not None and not isinstance(arguments, dict):
            return ToolResult(f"## Error from {name}\n\nThe arguments have to be a JSON object.", "refused")
        try:
            out = await self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return ToolResult("Relay can't be reached right now. Continue without it.", "unreachable")
        except (httpx.HTTPError, RelayUnavailable):
            return ToolResult("Relay didn't answer. Whatever you asked for may or may not have been done.", "no_answer")
        except RelayError as e:
            return ToolResult(f"## Error from {name}\n\n{e}", "refused")
        data = out.get("structuredContent") or {}
        return ToolResult("\n\n".join(c["text"] for c in out["content"] if c["type"] == "text"),
                          data.get("failure", "refused") if out.get("isError") else None, data)

    async def _load(self) -> None:
        """Instructions and tools: at the start, and again after a reconnect, as Relay may have been updated."""
        try:
            hello = await self._rpc("initialize", {"protocolVersion": MCP_VERSION, "capabilities": {},
                                                   "clientInfo": {"name": "relay-client", "version": "0.1.0"}})
            self.instructions = hello.get("instructions") or ""
            self._tools = (await self._rpc("tools/list", {}))["tools"]
        except httpx.HTTPError as e:
            raise RelayUnavailable(str(e) or type(e).__name__) from e

    async def _rpc(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """One MCP request. Relay's endpoint is stateless and answers in JSON, so that is all it takes."""
        self._calls += 1
        r = await self._http.post("/mcp", json={"jsonrpc": "2.0", "id": self._calls, "method": method, "params": params},
                                  headers={"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MCP_VERSION})
        if r.status_code == 401:
            raise RelayAuthError("Relay doesn't accept this token")
        if r.status_code >= 500:
            raise RelayUnavailable(f"Relay answered {r.status_code}")
        try:
            data = r.json()
        except ValueError as e:
            raise RelayUnavailable(f"Relay answered {r.status_code} without JSON") from e
        if "error" in data:
            error = data["error"]
            raise RelayError(error["message"] if isinstance(error, dict) else str(error))
        return data["result"]
