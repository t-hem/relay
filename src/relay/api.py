"""The Relay HTTP API. Shims, hooks, apps and (later) the web UI all use it."""


import asyncio
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import config
from .db import Database
from .store import Caller, RelayError, Store


class ShimRegistration(BaseModel):
    harness: str
    host: str
    ancestors: list[int]
    resume_participant_id: str | None = None


class SessionStart(BaseModel):
    harness: str
    host: str
    session_id: str
    source: str = "startup"
    ancestors: list[int]
    cwd: str = ""
    model: str = ""
    parent_session_id: str | None = None


class SessionEnd(BaseModel):
    harness: str
    session_id: str
    reason: str = ""


class AppRegistration(BaseModel):
    app_key: str
    description: str
    model: str = ""


class Profile(BaseModel):
    description: str | None = None
    model: str | None = None


class DirectMessage(BaseModel):
    recipient_id: str
    body: str = Field(min_length=1)
    delivery: str = "passive"


class ChannelPost(BaseModel):
    body: str = Field(min_length=1)


def create_app(store: Store | None = None, sweep_interval: float | None = None) -> FastAPI:
    if store is None:
        store = Store(Database(config.db_path()), presence_timeout=config.PRESENCE_TIMEOUT)
    interval = sweep_interval if sweep_interval is not None else config.PRESENCE_TIMEOUT / 3

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async def sweeper() -> None:
            while True:
                await asyncio.sleep(interval)
                store.sweep()

        task = asyncio.create_task(sweeper())
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(title="Relay", lifespan=lifespan)
    app.state.store = store

    @app.exception_handler(RelayError)
    async def relay_error(request: Request, exc: RelayError) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)

    def caller(authorization: Annotated[str | None, Header()] = None) -> Caller:
        token = authorization.removeprefix("Bearer ").strip() if authorization else None
        return store.authenticate(token)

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
        store.session_end(body.harness, body.session_id, body.reason)
        return {"ok": True}

    @app.post("/v1/apps")
    def register_app(body: AppRegistration) -> dict[str, Any]:
        return store.register_app(body.app_key, body.description, body.model)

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

    @app.get("/v1/participants")
    def participants(online: bool = False) -> list[dict[str, Any]]:
        return store.list_participants(online_only=online)

    @app.get("/v1/participants/{participant_id}")
    def participant(participant_id: str) -> dict[str, Any]:
        return store.get_participant(participant_id)

    @app.post("/v1/dms")
    def send_dm(body: DirectMessage, me: Me) -> dict[str, Any]:
        return store.send_dm(me, body.recipient_id, body.body, body.delivery)

    @app.post("/v1/channels/{channel}/messages")
    def post_to_channel(channel: str, body: ChannelPost, me: Me) -> dict[str, Any]:
        return store.post_to_channel(me, channel, body.body)

    @app.get("/v1/me/unread")
    def unread(me: Me) -> list[dict[str, Any]]:
        return store.get_unread(me)

    @app.get("/v1/history")
    def history(
        me: Me, target: Annotated[str, Query(alias="with")] = "#general", limit: int = 50
    ) -> list[dict[str, Any]]:
        return store.history(me, target, limit)

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(create_app(), host=config.bind_host(), port=config.port())
