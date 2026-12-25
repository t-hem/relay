import asyncio
import contextlib
import logging

import httpx
import pytest

from relay import bridge, outage, switchboard

REQ = httpx.Request("POST", "http://relay/v1/sessions/wait")


def status(code):
    return httpx.HTTPStatusError(str(code), request=REQ, response=httpx.Response(code, request=REQ))


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(outage.time, "monotonic", lambda: now[0])
    return now


def lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records]


def test_a_restart_is_not_logged_and_a_long_outage_is_logged_once(caplog, clock):
    caplog.set_level("INFO")
    o = outage.Outage(logging.getLogger("t"))
    for _ in range(10):  # every session fails once, now and then
        assert o.failed(httpx.ConnectError("refused")) and o.failed(status(502))
        clock[0] += 5
        o.answered()
        clock[0] += 60
    assert lines(caplog) == []
    for _ in range(20):
        assert o.failed(status(502))
        clock[0] += 5
    o.answered()
    o.answered()
    assert [level for level, _ in lines(caplog)] == ["WARNING", "INFO"]
    assert "for 15 s now" in lines(caplog)[0][1] and lines(caplog)[1][1] == "Relay answers again, after 100 s"


def test_other_failures_are_left_to_the_caller():
    o = outage.Outage(logging.getLogger("t"))
    assert not o.failed(status(500)) and not o.failed(status(401)) and not o.failed(httpx.ReadTimeout("slow"))
    assert o.since is None


@pytest.mark.anyio
async def test_the_bridge_stays_quiet_through_a_restart_but_logs_other_errors(caplog, clock, monkeypatch):
    replies = [502, httpx.ConnectError("refused"), 500, 200, 502, 502, 502, 502]
    seen = []

    def server(request):
        if not replies:
            raise asyncio.CancelledError
        r = replies.pop(0)
        seen.append(r)
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r, json={"current": True})

    async def nap(seconds):
        clock[0] += seconds

    monkeypatch.setattr(bridge.asyncio, "sleep", nap)
    async with httpx.AsyncClient(transport=httpx.MockTransport(server), base_url="http://relay") as http:
        link = bridge.SessionLink({"session": {"id": "s"}, "adapterId": "codex", "socket": ""}, http, "h")
        link.conversation, link.binding = "c", object()
        with contextlib.suppress(asyncio.CancelledError):
            await link._wakes()
    assert not replies
    warnings = [m for level, m in lines(caplog) if level == "WARNING"]
    assert len(warnings) == 2
    assert warnings[0].startswith("wake poll for c failed") and "500" in warnings[0]
    assert warnings[1].startswith("Relay can't be reached for 15 s now")


@pytest.mark.anyio
async def test_a_session_that_loses_relay_while_linking_is_quiet_too(caplog):
    class Link:
        record = {"socket": "x"}
        outage = outage.Outage(logging.getLogger("t"))

        def __init__(self, e):
            self.e = e

        async def run(self):
            raise self.e

    await bridge._guarded(Link(httpx.ConnectError("refused")))
    assert lines(caplog) == []
    await bridge._guarded(Link(ValueError("broken")))
    assert lines(caplog) == [("WARNING", "binding x: ValueError('broken')")]


@pytest.mark.anyio
async def test_switchboard_sync_stays_quiet_through_a_restart(caplog, clock, monkeypatch):
    replies = [502, 200, 502, 502, 502, 500, 500]

    def server(request):
        return httpx.Response(replies.pop(0), json={})

    async def sessions(self):
        return []

    async def nothing(*a):
        pass

    async def nap(seconds):
        clock[0] += seconds
        if not replies:
            raise asyncio.CancelledError

    client = httpx.AsyncClient
    monkeypatch.setattr(switchboard.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(server), base_url="http://relay"))
    monkeypatch.setattr(switchboard, "configured_url", lambda: "http://sb")
    monkeypatch.setattr(switchboard, "configured_token", lambda: "x")
    monkeypatch.setattr(switchboard.SwitchboardClient, "sessions", sessions)
    monkeypatch.setattr(switchboard, "carry_out", nothing)
    monkeypatch.setattr(switchboard.asyncio, "sleep", nap)
    with contextlib.suppress(asyncio.CancelledError):
        await switchboard.sync_forever("http://relay")
    warnings = [m for level, m in lines(caplog) if level == "WARNING"]
    assert len(warnings) == 2
    assert warnings[0].startswith("Relay can't be reached for 20 s now") and "500" in warnings[1]
