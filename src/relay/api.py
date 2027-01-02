"""The Relay HTTP API. Shims, hooks, apps and the web UI all use it."""


import asyncio
import json
import logging
from contextlib import asynccontextmanager, suppress
from importlib import resources
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import HUMAN_ID
from . import files as file_limits
from . import agentview, catalog, config, external_api, procs, switchboard
from .db import Database
from .identity import IdentityError
from .reqlog import LoggingTransport, LogMiddleware, RequestLog, quiet_polls
from .store import Caller, RelayError, Store, Unauthorized
from .wakes import SETTLED

# How long a send waits to learn whether the wake arrived. Bridge deliveries are confirmed in about
# 2 seconds, 4 at most so far; clients give up on a call after 10.
WAKE_WAIT = 6.0


class ShimRegistration(BaseModel):
    harness: str
    host: str
    ancestors: list[int]
    resume_participant_id: str | None = None
    bridge_conversation: str | None = None
    bridge_harness_pid: int | None = None
    bridge_problem: str = ""  # why the binding couldn't say which conversation this is


class SessionStart(BaseModel):
    harness: str
    host: str
    session_id: str
    source: str = "startup"
    ancestors: list[int]
    cwd: str = ""
    model: str = ""
    parent_session_id: str | None = None
    profile: str = ""
    delivery_modes: list[str] = []
    tools_revision: int = 0  # 0: a hook from before agent identities
    wake_problem: str | None = None  # relay-bridge: why this harness can't take wakes, "" if it can
    turn: str | None = None  # relay-bridge: "busy" or "idle"; a hook doesn't know


class SessionRef(BaseModel):
    harness: str
    session_id: str


class Heartbeat(SessionRef):
    cwd: str | None = None


class ModelReport(SessionRef):
    model: str


class InboxRequest(SessionRef):
    turn: bool = False   # a prompt was submitted: a real turn
    start: bool = False  # session start, resume, clear or compaction
    split: bool = False  # failed wakes apart from the rest


class ChannelCreate(BaseModel):
    name: str
    topic: str = ""


class ChannelUpdate(BaseModel):
    name: str | None = None
    topic: str | None = None
    archived: bool | None = None


class RoleBody(BaseModel):
    description: str = ""
    grants: list[str] = []
    denies: list[str] = []


class RoleOrder(BaseModel):
    ids: list[str]


class RolesBody(BaseModel):
    roles: list[str]


class OverrideBody(BaseModel):
    subject_kind: str   # role | participant
    subject_id: str
    permission: str
    effect: str         # allow | deny | inherit


class GroupBody(BaseModel):
    description: str = ""
    members: list[str] = []
    color: str | None = None


class GroupOrder(BaseModel):
    ids: list[int]


class AckBody(BaseModel):
    status: str | None = None      # acks.STATUSES; "ack" if left out
    request_id: str | None = None  # the same one on a retry, which then changes nothing
    note: str = ""  # refused if set: only clients from before 2026-12-24 have it


class ContactBody(BaseModel):
    participant_id: str | None = None  # None clears it


class ProfileBody(BaseModel):
    application: str | None = None
    responsibilities: str | None = None


class TaskCreate(BaseModel):
    action: str
    owner_id: str | None = None
    application: str | None = None
    scope: str | None = None
    resources: list[str] | None = None
    state: str | None = None
    blocker: str | None = None
    refs: list[str] | None = None
    collaborators: list[str] | None = None
    private: bool | None = None


class TaskUpdate(BaseModel):
    revision: int
    action: str | None = None
    application: str | None = None
    scope: str | None = None
    resources: list[str] | None = None
    state: str | None = None
    blocker: str | None = None
    refs: list[str] | None = None
    collaborators: list[str] | None = None
    private: bool | None = None


class TaskFinish(BaseModel):
    outcome: str = "done"
    note: str = ""


class LaunchOutcome(BaseModel):
    ok: bool
    session_id: str | None = None
    error: str | None = None
    uncertain: bool = False


class StartTeammate(BaseModel):
    mode: str
    idempotency_key: str
    member_id: str | None = None
    harness: str | None = None
    profile: str | None = None  # what sessions started before 2026-12-26 call it
    brief: str = ""
    application: str | None = None


class TeamFolder(BaseModel):
    folder: str = ""


class TeamMemberBody(BaseModel):
    lead_id: str


class SettingValue(BaseModel):
    participant_ids: list[str] | None = None  # list settings
    value: int | None = None                  # number settings
    text: str | None = None                   # the time zone
    names: list[str] | None = None            # the harnesses leads can hire


class NameClaim(BaseModel):
    name: str


class Username(BaseModel):
    username: str | None = None


class TurnEvent(SessionRef):
    state: str  # start | end


class QuestionReport(SessionRef):
    question: str = Field(max_length=64)  # a hash


class SessionWait(BaseModel):
    harness: str
    session_id: str
    timeout: float = 25.0
    transport: str = "listener"  # listener (a hook prints it) | bridge (relay-bridge delivers it)


class DeliveryReport(BaseModel):
    harness: str
    session_id: str
    wake_ids: list[int] = []
    delivery_id: str | None = None
    state: str
    detail: str = ""
    turn_started: bool = False  # the harness said this delivery started a turn


class SessionEnd(BaseModel):
    harness: str
    session_id: str
    reason: str = ""
    had_activity: bool | None = None


class SwitchboardSessions(BaseModel):
    host: str
    sessions: list[dict[str, Any]]


class Profile(BaseModel):
    description: str | None = None
    model: str | None = None


class DirectMessage(BaseModel):
    recipient_id: str
    body: str = Field(min_length=1)
    delivery: str | None = None  # ignored: every DM wakes (older clients still send it)
    reply_to: int | None = None
    files: list[str] = []  # IDs from uploading them


class ChannelPost(BaseModel):
    body: str = Field(min_length=1)
    reply_to: int | None = None


    files: list[str] = []  # IDs from uploading them


class AttentionBody(BaseModel):
    reason: str


class PinBody(BaseModel):
    pinned: bool = True


OPERATOR = Caller(participant_id=HUMAN_ID)


def create_app(
    store: Store | None = None,
    sweep_interval: float | None = None,
    switchboard_url: str | None | bool = True,
) -> FastAPI:
    """`switchboard_url`: True reads the configured daemon, None/False disables, a string overrides."""
    if store is None:
        store = Store(Database(config.db_path()), presence_timeout=config.PRESENCE_TIMEOUT)
    interval = sweep_interval if sweep_interval is not None else config.PRESENCE_TIMEOUT / 3
    reqlog = RequestLog(store)

    ui_clients: set[asyncio.Queue[str | None]] = set()
    closing = False

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop = asyncio.get_running_loop()

        def fan_out(kind: str, data: dict[str, Any]) -> None:
            # Store calls run in worker threads; hand events to the loop safely.
            event = f"event: {kind}\ndata: {json.dumps(data)}\n\n"
            for q in list(ui_clients):
                loop.call_soon_threadsafe(q.put_nowait, event)

        unsubscribe = store.subscribe(fan_out)

        async def sweeper() -> None:
            while True:
                await asyncio.sleep(interval)
                store.sweep()
                if ui_clients:
                    store.touch_human()
                    # Timeouts are computed on read, so nudge UIs to refresh presence.
                    fan_out("participants", {})

        tasks = [asyncio.create_task(sweeper())]

        sb_url = switchboard.configured_url() if switchboard_url is True else (switchboard_url or None)
        sb = (switchboard.SwitchboardClient(sb_url, switchboard.configured_token(), transport=LoggingTransport(reqlog))
              if sb_url else None)
        if sb is not None:
            host = procs.hostname()

            async def switchboard_titles() -> None:
                while True:
                    sessions = await sb.sessions()
                    if sessions is not None:
                        result = await asyncio.to_thread(store.switchboard_inventory, host, switchboard.slim(sessions))
                        async def report(launch_id: str, outcome: dict[str, Any]) -> None:
                            await asyncio.to_thread(store.launch_result, launch_id, outcome["ok"],
                                                    outcome.get("session_id"), outcome.get("error"), outcome.get("uncertain", False))
                        await switchboard.carry_out(sb, result, report)
                    await asyncio.sleep(10)

            tasks.append(asyncio.create_task(switchboard_titles()))
        try:
            async with mcp.running():
                yield
        finally:
            for t in tasks:
                t.cancel()
            unsubscribe()
            if sb is not None:
                await sb.close()

    app = FastAPI(title="Relay", lifespan=lifespan)
    app.state.store = store

    def begin_shutdown() -> None:
        """Let the requests that wait for news (agents' long polls, open web pages) end by themselves."""
        nonlocal closing
        closing = True
        for q in list(ui_clients):
            q.put_nowait(None)

    app.state.begin_shutdown = begin_shutdown
    mcp = external_api.install(app, store, reqlog)

    def token_owner(token: str | None) -> str | None:
        try:
            return store.authenticate(token).participant_id
        except Unauthorized:
            return None

    app.add_middleware(LogMiddleware, log=reqlog, caller_of=token_owner)

    @app.exception_handler(RelayError)
    async def relay_error(request: Request, exc: RelayError) -> JSONResponse:
        body: dict[str, Any] = {"error": str(exc)}
        if getattr(exc, "current", None) is not None:
            body["current"] = exc.current
        return JSONResponse(body, status_code=exc.status)

    @app.exception_handler(IdentityError)
    async def identity_error(request: Request, exc: IdentityError) -> JSONResponse:
        body: dict[str, Any] = {"error": str(exc), "code": exc.code}
        if exc.identity is not None:
            body["self"] = exc.identity
        return JSONResponse(body, status_code=exc.status)

    def caller(request: Request, authorization: Annotated[str | None, Header()] = None) -> Caller:
        token = authorization.removeprefix("Bearer ").strip() if authorization else None
        me = store.authenticate(token)
        request.state.caller = me
        return me

    def error_text(data: Any) -> str:
        """The refusal in words, from Relay's own errors or FastAPI's validation errors."""
        if not isinstance(data, dict):
            return "Relay couldn't do that."
        if data.get("error"):
            return str(data["error"])
        detail = data.get("detail")
        if isinstance(detail, list):
            return "; ".join(f"{'.'.join(map(str, d.get('loc', [])[1:]))} is not valid ({d.get('msg', '')})" for d in detail)
        return str(detail or "Relay couldn't do that.")

    @app.middleware("http")
    async def caller_identity(request: Request, call_next: Any) -> Any:
        """Every response to an authenticated caller says who that caller is, so the MCP
        server can show it beside each tool result (X-Relay-Identity, compact JSON)."""
        response = await call_next(request)
        me = getattr(request.state, "caller", None)
        if me is None and request.url.path.startswith("/v1/") and request.headers.get("authorization"):
            try:  # routes without the caller dependency, such as the participant list
                token = request.headers["authorization"].removeprefix("Bearer ").strip()
                me = await asyncio.to_thread(store.authenticate, token)
            except Unauthorized:
                me = None
        tool = request.headers.get("x-relay-tool")
        if tool in catalog.load()["tools"]:  # a client that shows the result to a model: give it the text
            data = json.loads(b"".join([chunk async for chunk in response.body_iterator]) or b"null")

            def text() -> str:
                view = agentview.view(store, me.participant_id if me is not None else None)
                if response.status_code < 400:
                    return view.result(tool, data)
                return view.error(tool, error_text(data))

            said = await asyncio.to_thread(text)
            response = JSONResponse(said if response.status_code < 400 else {"error": said}, status_code=response.status_code,
                                    headers={"X-Relay-Rendered": "1"})
            if response.status_code < 400 and tool in ("send_dm", "post_to_channel") and request.headers.get("x-relay-structured"):
                response.headers["X-Relay-Result"] = json.dumps({"message_id": data["message"]["id"], "wakes": [
                    {k: r[k] for k in ("recipient_id", "status", "turn_started", "read", "error")} for r in data["wakes"]]})
            if response.status_code < 400 and tool == "get_message" and request.headers.get("x-relay-structured"):
                [facts] = await asyncio.to_thread(store.message_facts, [data["id"]])
                response.headers["X-Relay-Result"] = json.dumps(facts)
            if response.status_code < 400 and tool == "ack_message" and request.headers.get("x-relay-structured"):
                response.headers["X-Relay-Result"] = json.dumps({"message_id": data["acknowledged"], "changed": data["status"] == "acknowledged",
                                                                 **{k: data[k] for k in ("ack_status", "previous_status")}})
            if response.status_code < 400 and tool == "get_application_contact" and request.headers.get("x-relay-structured"):
                response.headers["X-Relay-Result"] = json.dumps(data)
        if me is not None:
            response.headers["X-Relay-Identity"] = await asyncio.to_thread(store.identity_json, me.participant_id)
        return response

    Me = Annotated[Caller, Depends(caller)]

    # -- binding (used by harness plugins) ---------------------------------

    @app.post("/v1/shims")
    def register_shim(body: ShimRegistration) -> dict[str, Any]:
        return store.register_shim(**body.model_dump())

    @app.delete("/v1/shims/me")
    def close_shim(me: Me) -> dict[str, Any]:
        store.shim_closed(me)
        return {"ok": True}

    @app.post("/v1/sessions/start")
    def session_start(body: SessionStart) -> dict[str, Any]:
        return store.session_start(**body.model_dump())

    @app.post("/v1/sessions/end")
    def session_end(body: SessionEnd) -> dict[str, Any]:
        return store.session_end(body.harness, body.session_id, body.reason, body.had_activity)

    @app.post("/v1/sessions/heartbeat")
    def session_heartbeat(body: Heartbeat) -> dict[str, Any]:
        return store.session_heartbeat(body.harness, body.session_id, body.cwd)

    @app.post("/v1/sessions/inbox")
    def session_inbox(body: InboxRequest) -> dict[str, Any]:
        return store.inbox_notice(body.harness, body.session_id, turn=body.turn, start=body.start, split=body.split)

    @app.post("/v1/sessions/model")
    def session_model(body: ModelReport) -> dict[str, Any]:
        return store.set_model(body.harness, body.session_id, body.model)

    @app.post("/v1/sessions/turn")
    def session_turn(body: TurnEvent) -> dict[str, Any]:
        return store.turn_event(body.harness, body.session_id, body.state)

    @app.post("/v1/sessions/question")
    def session_question(body: QuestionReport) -> dict[str, Any]:
        return {"reminder": store.question_reminder(body.harness, body.session_id, body.question)}

    @app.post("/v1/sessions/delivery")
    def session_delivery(body: DeliveryReport) -> dict[str, Any]:
        return store.record_delivery(body.harness, body.session_id, body.wake_ids, body.delivery_id, body.state, body.detail,
                                     body.turn_started)

    @app.post("/v1/sessions/wait")
    async def session_wait(body: SessionWait) -> dict[str, Any]:
        """Long poll for a session's wake transport: returns as soon as there
        is something to wake the agent with, the session ends, or `timeout` passes."""
        deadline = asyncio.get_running_loop().time() + max(0.0, min(body.timeout, 55.0))
        while True:
            result = await asyncio.to_thread(store.wake_check, body.harness, body.session_id,
                                             "bridge" if body.transport == "bridge" else "listener")
            if result["wake"] or not result["current"] or asyncio.get_running_loop().time() >= deadline:
                if result["wake"]:
                    await asyncio.to_thread(
                        reqlog.add, "wake", f"{body.harness} {body.session_id}", method="WAKE", status=200,
                        caller=result["senders"][0] if len(result["senders"]) == 1 else None,
                        peer=result["participant_id"], polling=False,
                        request={"recipient": result["participant_id"], "senders": result["senders"],
                                 "message_ids": result["message_ids"]},
                        response=result["wake"],
                    )
                return result
            await asyncio.sleep(1.0)
            if closing:  # nothing to wake with; the listener asks again once Relay is back
                return result

    @app.post("/v1/switchboard/sessions")
    def switchboard_sessions(body: SwitchboardSessions) -> dict[str, Any]:
        """Another machine's Switchboard sessions, pushed by its relay-switchboard-sync."""
        return store.switchboard_inventory(body.host, switchboard.slim(body.sessions))

    @app.post("/v1/switchboard/launches/{launch_id}")
    def switchboard_launch_result(launch_id: str, body: LaunchOutcome) -> dict[str, Any]:
        return store.launch_result(launch_id, body.ok, body.session_id, body.error, body.uncertain)

    @app.post("/v1/heartbeat")
    def heartbeat(me: Me) -> dict[str, Any]:
        return store.heartbeat(me)

    # -- the messaging surface (mirrors the MCP tools) ---------------------

    @app.get("/v1/me")
    def whoami(me: Me) -> dict[str, Any]:
        if me.participant_id is None:
            return {"bound": False}
        return {"bound": True, **store.get_participant(me.participant_id)}

    @app.patch("/v1/me")
    def update_profile(body: Profile, me: Me) -> dict[str, Any]:
        return store.update_profile(me, body.description, body.model)

    @app.get("/v1/me/identity")
    def my_identity(me: Me) -> dict[str, Any]:
        return store.identity(me.participant_id)

    @app.put("/v1/me/attention")
    def request_attention(body: AttentionBody, me: Me) -> dict[str, Any]:
        return store.request_attention(me, body.reason)

    @app.delete("/v1/me/attention")
    def clear_attention(me: Me) -> dict[str, Any]:
        return store.clear_attention(me)

    @app.post("/ui/attention/{request_id}/dismiss")
    def dismiss_attention(request_id: str) -> dict[str, Any]:
        return store.dismiss_attention(request_id)

    @app.post("/v1/me/name")
    def set_my_name(body: NameClaim, me: Me) -> dict[str, Any]:
        return store.set_my_name(me, body.name)

    @app.get("/v1/participants")
    def participants(online: bool = False, authorization: Annotated[str | None, Header()] = None) -> list[dict[str, Any]]:
        rows = store.list_participants(online_only=online)
        me = None
        if authorization:
            try:
                me = store.authenticate(authorization.removeprefix("Bearer ").strip()).participant_id
            except Unauthorized:
                me = None
        if me is not None:  # per request, never stored: each caller sees only itself as self
            rows = [{**p, "is_self": p["id"] == me} for p in rows]
        return rows

    @app.get("/v1/participants/{participant_id}")
    def participant(participant_id: str) -> dict[str, Any]:
        return store.get_participant(participant_id)

    async def with_wakes(sent: dict[str, Any], tool: str | None) -> dict[str, Any]:
        """Add how the message's wakes went. For a caller that shows the result to a model, wait a
        moment for the harness to confirm; a wake that has to wait for a turn to end is not waited for."""
        mid = sent["message"]["id"]
        deadline = asyncio.get_running_loop().time() + (WAKE_WAIT if tool else 0)
        while True:
            reports = await asyncio.to_thread(store.wake_reports, mid)
            open_ = [r for r in reports if r["status"] not in (*SETTLED, "batched") and not r["read"] and not r["error"]]
            if not open_ or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.2)
        if tool:
            await asyncio.to_thread(store.wake_sender_told, mid)
        return {**sent, "wakes": reports}

    ToolName = Annotated[str | None, Header(alias="x-relay-tool")]

    @app.post("/v1/dms")
    async def send_dm(body: DirectMessage, me: Me, tool: ToolName = None) -> dict[str, Any]:
        return await with_wakes(await asyncio.to_thread(store.send_dm, me, body.recipient_id, body.body, body.reply_to, body.files), tool)

    @app.post("/v1/channels/{channel}/messages")
    async def post_to_channel(channel: str, body: ChannelPost, me: Me, tool: ToolName = None) -> dict[str, Any]:
        return await with_wakes(await asyncio.to_thread(store.post_to_channel, me, channel, body.body, body.reply_to, body.files), tool)

    # -- files (files.py) -----------------------------------------------------------------------

    async def take_file(request: Request, who: str, name: str, size: int | None, sha256: str | None) -> dict[str, Any]:
        """The request's body is the file, written to disk as it arrives."""
        up = None
        try:
            up = await asyncio.to_thread(store.begin_upload, who, name, size)
            async for data in request.stream():
                await asyncio.to_thread(up.write, data)
            if size is not None and up.size != size:
                raise RelayError("the file changed or broke off while it was being sent; try again")
        except BaseException as e:
            if up is not None:
                up.drop()
            if isinstance(e, RelayError):  # take the rest, or the sender never gets to read why
                with suppress(Exception):
                    async with asyncio.timeout(20):
                        async for _ in request.stream():
                            pass
            raise
        return await asyncio.to_thread(store.finish_upload, up, sha256)

    def give_file(who: str, file_id: str, view: bool = False) -> FileResponse:
        """Only real images and, as plain text, text are ever shown by the browser. Everything else is saved."""
        f, path = store.open_file(who, file_id)
        shown = view and (f["image"] or f["text"])
        kind = "application/octet-stream" if not shown else f["media_type"] if f["image"] else "text/plain; charset=utf-8"
        return FileResponse(path, media_type=kind, filename=f["name"], content_disposition_type="inline" if shown else "attachment", headers={
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'",
            "Cache-Control": "private, max-age=3600, immutable"})  # a file never changes

    @app.post("/v1/files")
    async def upload_file(request: Request, me: Me, name: str, size: int | None = None, sha256: str | None = None) -> dict[str, Any]:
        return await take_file(request, store._require_bound(me), name, size, sha256)

    @app.get("/v1/files")
    def list_files(me: Me, where: Annotated[str | None, Query(alias="with")] = None, limit: int = 30) -> list[dict[str, Any]]:
        return store.list_files(store._require_bound(me), where, limit)

    @app.get("/v1/files/{file_id}")
    def get_file(file_id: str, me: Me) -> dict[str, Any]:
        return store.open_file(store._require_bound(me), file_id)[0]

    @app.get("/v1/files/{file_id}/content")
    def file_content(file_id: str, me: Me) -> FileResponse:
        return give_file(store._require_bound(me), file_id)

    @app.get("/v1/files/{file_id}/lines")
    def read_file(file_id: str, me: Me, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        return store.read_file(store._require_bound(me), file_id, start_line, end_line)

    @app.get("/v1/files/{file_id}/search")
    def search_file(file_id: str, me: Me, text: str, context: int = 2, start_line: int = 1) -> dict[str, Any]:
        return store.search_file(store._require_bound(me), file_id, text, context, start_line)

    @app.post("/ui/files")
    async def ui_upload_file(request: Request, name: str, size: int | None = None) -> dict[str, Any]:
        return await take_file(request, HUMAN_ID, name, size, None)

    @app.get("/ui/files/{file_id}/content")
    def ui_file_content(file_id: str, view: bool = False) -> FileResponse:
        return give_file(HUMAN_ID, file_id, view)

    @app.get("/v1/me/unread")
    def unread(me: Me) -> list[dict[str, Any]]:
        return store.get_unread(me)

    @app.post("/v1/messages/{message_id}/ack")
    def ack_message(message_id: int, body: AckBody, me: Me) -> dict[str, Any]:
        return store.ack_message(me, message_id, body.note, body.status, body.request_id)

    @app.get("/v1/team")
    def team(me: Me, application: str | None = None, availability: str | None = None) -> dict[str, Any]:
        return store.roster_of(store._require_bound(me), application, availability)

    @app.post("/v1/team/launches")
    def start_teammate(body: StartTeammate, me: Me) -> dict[str, Any]:
        return store.start_teammate(store._require_bound(me), body.mode, body.idempotency_key, body.member_id,
                                    body.harness or body.profile, body.brief, body.application)

    @app.get("/v1/team/launches/{launch_id}")
    def launch_status(launch_id: str, me: Me) -> dict[str, Any]:
        return store.get_launch_status(store._require_bound(me), launch_id)

    @app.post("/v1/team/{member_id}/stop")
    def stop_teammate(member_id: str, me: Me) -> dict[str, Any]:
        return store.stop_teammate(store._require_bound(me), member_id)

    @app.get("/v1/me/context")
    def my_context(me: Me) -> str:
        return store.context_packet(store._require_bound(me))

    @app.get("/v1/application-contact")
    def application_contact(me: Me, application: str, channel: str | None = None) -> dict[str, Any]:
        return store.application_contact(application, channel, viewer=store._require_bound(me))

    @app.get("/v1/channels")
    def my_channels(me: Me) -> dict[str, Any]:
        return store.channels_for(store._require_bound(me))

    @app.post("/v1/channels")
    def agent_create_channel(body: ChannelCreate, me: Me) -> dict[str, Any]:
        return store.create_channel(body.name, body.topic, created_by=store._require_bound(me))

    @app.get("/v1/messages/{message_id}")
    def get_message(message_id: int, me: Me) -> dict[str, Any]:
        return store.get_message(store._require_bound(me), message_id)

    @app.put("/v1/messages/{message_id}/pin")
    def pin_message(message_id: int, body: PinBody, me: Me) -> dict[str, Any]:
        return store.pin_message(store._require_bound(me), message_id, body.pinned)

    @app.get("/v1/tasks")
    def list_tasks(me: Me, mine: bool = False, application: str | None = None, state: str | None = None,
                   resource: str | None = None, include_finished: bool = False, limit: int = 100) -> list[dict[str, Any]]:
        return store.list_tasks(store._require_bound(me), mine, application, state, resource, include_finished, limit)

    @app.get("/v1/tasks/{ref}")
    def get_task(ref: str, me: Me) -> dict[str, Any]:
        return store.get_task(store._require_bound(me), ref)

    @app.post("/v1/tasks")
    def create_task(body: TaskCreate, me: Me) -> dict[str, Any]:
        f = body.model_dump(exclude_none=True)
        return store.create_task(store._require_bound(me), f.pop("action"), f.pop("owner_id", None), **f)

    @app.patch("/v1/tasks/{ref}")
    def update_task(ref: str, body: TaskUpdate, me: Me) -> dict[str, Any]:
        f = body.model_dump(exclude_none=True)
        return store.update_task(store._require_bound(me), ref, f.pop("revision"), **f)

    @app.post("/v1/tasks/{ref}/finish")
    def finish_task(ref: str, body: TaskFinish, me: Me) -> dict[str, Any]:
        return store.finish_task(store._require_bound(me), ref, body.outcome, body.note)

    @app.get("/v1/history")
    def history(
        me: Me, target: Annotated[str, Query(alias="with")] = "#general", limit: int = 50, before: int | None = None
    ) -> list[dict[str, Any]]:
        return store.history(me, target, limit, before)

    # -- web UI (local network only; acts as the operator) ------------------------

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return resources.files("relay").joinpath("ui/index.html").read_text()

    @app.get("/ui/state")
    def ui_state() -> dict[str, Any]:
        return {
            "me": HUMAN_ID,
            "participants": store.list_participants(),
            "conversations": store.list_conversations(),
            "channel_viewers": store.channel_viewers(),
            "groups": store.list_groups(),
            "roles": store.roles_by_participant(),
            "mention_roles": store.mention_roles(),
            "attention": store.open_attention(),
            "wake_limits": store.wake_limits(),
            "files": {"limits": store.file_limits(), "used": store.files_used()},
            "timezone": str(store.timezone()),
        }

    @app.put("/ui/settings/{key}")
    def ui_set_setting(key: str, body: SettingValue) -> dict[str, Any]:
        if key in file_limits.LIMITS:
            return {"limits": store.set_file_limit(key, body.value), "used": store.files_used()}
        if key == "team_size":
            return {"team_size": store.set_team_size(body.value)}
        if key == "team_harnesses":
            return {"team_harnesses": store.set_team_harnesses(body.names)}
        if key == "timezone":
            return {"timezone": store.set_timezone(body.text)}
        return store.set_wake_limit(key, body.value)

    @app.get("/ui/conversations/{conversation_id}/messages")
    def ui_messages(conversation_id: int, limit: int = 200, start: int | None = None) -> list[dict[str, Any]]:
        return store.messages_in(conversation_id, limit, start)

    @app.get("/ui/conversations/{conversation_id}/pins")
    def ui_pins(conversation_id: int) -> list[dict[str, Any]]:
        return store.pinned_in(conversation_id)

    @app.put("/ui/messages/{message_id}/pin")
    def ui_pin(message_id: int, body: PinBody) -> dict[str, Any]:
        return store.pin_message(HUMAN_ID, message_id, body.pinned)

    @app.post("/ui/channels/{channel}/messages")
    def ui_post(channel: str, body: ChannelPost) -> dict[str, Any]:
        return store.post_to_channel(OPERATOR, channel, body.body, body.reply_to, body.files)

    @app.post("/ui/dms")
    def ui_dm(body: DirectMessage) -> dict[str, Any]:
        return store.send_dm(OPERATOR, body.recipient_id, body.body, body.reply_to, body.files)

    @app.put("/ui/participants/{participant_id}/username")
    def ui_username(participant_id: str, body: Username) -> dict[str, Any]:
        return store.set_username(participant_id, body.username)

    @app.get("/ui/channels")
    def ui_channels() -> list[dict[str, Any]]:
        return store.list_channels()

    @app.post("/ui/channels")
    def ui_create_channel(body: ChannelCreate) -> dict[str, Any]:
        return store.create_channel(body.name, body.topic, created_by=HUMAN_ID)

    @app.patch("/ui/channels/{channel_id}")
    def ui_update_channel(channel_id: int, body: ChannelUpdate) -> dict[str, Any]:
        return store.update_channel(channel_id, name=body.name, topic=body.topic, archived=body.archived, actor=HUMAN_ID)

    @app.put("/ui/channels/{channel_id}/settings/{key}")
    def ui_set_channel_setting(channel_id: int, key: str, body: SettingValue) -> dict[str, Any]:
        return store.set_channel_setting(channel_id, key, body.participant_ids, body.value, actor=HUMAN_ID)

    @app.get("/ui/channels/{channel_id}/overrides")
    def ui_channel_overrides(channel_id: int) -> list[dict[str, Any]]:
        return store.channel_overrides(channel_id)

    @app.put("/ui/channels/{channel_id}/overrides")
    def ui_set_channel_override(channel_id: int, body: OverrideBody) -> list[dict[str, Any]]:
        return store.set_channel_override(channel_id, body.subject_kind, body.subject_id, body.permission,
                                          body.effect, actor=HUMAN_ID)

    @app.get("/ui/roles")
    def ui_roles() -> dict[str, Any]:
        return {"roles": store.list_roles(), "permissions": store.permission_catalog()}

    @app.put("/ui/roles/{role_id}")
    def ui_save_role(role_id: str, body: RoleBody) -> dict[str, Any]:
        return store.save_role(role_id, body.description, body.grants, actor=HUMAN_ID, denies=body.denies)

    @app.put("/ui/role-order")
    def ui_order_roles(body: RoleOrder) -> list[dict[str, Any]]:
        return store.order_roles(body.ids, actor=HUMAN_ID)

    @app.delete("/ui/roles/{role_id}")
    def ui_delete_role(role_id: str) -> dict[str, Any]:
        store.delete_role(role_id, actor=HUMAN_ID)
        return {"ok": True}

    @app.put("/ui/participants/{participant_id}/roles")
    def ui_set_roles(participant_id: str, body: RolesBody) -> dict[str, Any]:
        return store.set_participant_roles(participant_id, body.roles, actor=HUMAN_ID)

    @app.get("/ui/participants/{participant_id}/permissions")
    def ui_permissions(participant_id: str, channel: int | None = None) -> dict[str, Any]:
        return store.effective_permissions(participant_id, channel)

    @app.put("/ui/participants/{participant_id}/profile")
    def ui_set_profile(participant_id: str, body: ProfileBody) -> dict[str, Any]:
        return store.set_profile(participant_id, body.application, body.responsibilities, actor=HUMAN_ID)

    @app.get("/ui/application-contacts")
    def ui_contacts() -> list[dict[str, Any]]:
        return store.application_contacts()

    @app.put("/ui/application-contacts/{application:path}")
    def ui_set_contact(application: str, body: ContactBody) -> dict[str, Any]:
        return store.set_application_contact(application, body.participant_id)

    @app.get("/ui/applications")
    def ui_applications() -> list[str]:
        return store.applications()

    @app.get("/ui/tasks")
    def ui_tasks(include_finished: bool = False, application: str | None = None) -> list[dict[str, Any]]:
        return store.list_tasks(HUMAN_ID, include_finished=include_finished, application=application, limit=500)

    @app.patch("/ui/tasks/{ref}")
    def ui_update_task(ref: str, body: TaskUpdate) -> dict[str, Any]:
        f = body.model_dump(exclude_none=True)
        return store.update_task(HUMAN_ID, ref, f.pop("revision"), **f)

    @app.post("/ui/tasks/{ref}/finish")
    def ui_finish_task(ref: str, body: TaskFinish) -> dict[str, Any]:
        return store.finish_task(HUMAN_ID, ref, body.outcome, body.note)

    @app.get("/ui/teams")
    def ui_teams() -> dict[str, Any]:
        return {"members": store.list_teammates(HUMAN_ID), "rosters": store.rosters()}

    @app.put("/ui/teams/members/{member_id}")
    def ui_add_teammate(member_id: str, body: TeamMemberBody) -> dict[str, Any]:
        return store.add_teammate(body.lead_id, member_id)

    @app.post("/ui/teams/members/{member_id}/retire")
    def ui_retire_teammate(member_id: str) -> dict[str, Any]:
        store.retire_teammate(member_id)
        return {"ok": True}

    @app.post("/ui/teams/members/{member_id}/stop")
    def ui_stop_teammate(member_id: str) -> dict[str, Any]:
        return store.stop_teammate(HUMAN_ID, member_id)

    @app.put("/ui/teams/leads/{lead_id}/folder")
    def ui_team_folder(lead_id: str, body: TeamFolder) -> dict[str, Any]:
        return store.set_team_folder(lead_id, body.folder)

    @app.get("/ui/groups")
    def ui_groups() -> list[dict[str, Any]]:
        return store.list_groups()

    @app.put("/ui/groups/{name}")
    def ui_save_group(name: str, body: GroupBody) -> dict[str, Any]:
        return store.save_group(name, body.description, body.members, body.color, actor=HUMAN_ID)

    @app.put("/ui/group-order")
    def ui_order_groups(body: GroupOrder) -> list[dict[str, Any]]:
        return store.order_groups(body.ids, actor=HUMAN_ID)

    @app.delete("/ui/groups/{group_id}")
    def ui_delete_group(group_id: int) -> dict[str, Any]:
        store.delete_group(group_id, actor=HUMAN_ID)
        return {"ok": True}

    @app.get("/ui/audit")
    def ui_audit(limit: int = 200) -> list[dict[str, Any]]:
        return store.audit_entries(limit)

    @app.get("/ui/log")
    def ui_log(after: int = 0, before: int | None = None, limit: int = 200, polling: bool = False,
               direction: str | None = None, participant: str | None = None, q: str | None = None) -> dict[str, Any]:
        return reqlog.entries(after=after, before=before, limit=limit, polling=polling, direction=direction,
                              participant=participant, q=q)

    @app.get("/ui/events")
    async def ui_events(request: Request) -> StreamingResponse:
        q: asyncio.Queue[str | None] = asyncio.Queue()
        ui_clients.add(q)
        await asyncio.to_thread(store.touch_human)

        async def stream():
            try:
                yield "event: hello\ndata: {}\n\n"
                while not closing and not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=15)
                    except TimeoutError:
                        event = ": keepalive\n\n"
                    if event is None:
                        return
                    yield event
            finally:
                ui_clients.discard(q)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    return app


def main() -> None:
    import sys

    import uvicorn

    class Server(uvicorn.Server):
        async def shutdown(self, sockets: Any = None) -> None:
            app.state.begin_shutdown()  # the app's own shutdown event only comes once every request has ended
            await super().shutdown(sockets)

    quiet_polls()
    say = logging.StreamHandler()
    say.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.getLogger("relay").addHandler(say)
    logging.getLogger("relay").setLevel(logging.INFO)
    app = create_app()
    # The timeout is for a request that still doesn't end: without it a restart would wait until
    # systemd kills it, and agents' presence lapses meanwhile.
    server = Server(uvicorn.Config(app, host=config.bind_host(), port=config.port(), timeout_graceful_shutdown=3))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(3)  # as uvicorn.run does, so that systemd sees the failure
