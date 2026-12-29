"""relay-bridge against a scripted binding on a real Unix socket and an in-process Relay server."""

import asyncio
import contextlib
import json

import httpx
import pytest

from relay import bridge
from relay.api import create_app
from relay.db import Database
from relay.store import Caller, Store

SESSION = {"id": "s1", "generation": 0}
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeBinding:
    """Answers hello/snapshot/subscribe/injectContext/deliver and lets the test push events."""

    def __init__(self, path, conversation="conv-1", caps=("deliver", "injectContext", "injectContext.nextAction")):
        self.path, self.conversation, self.caps = path, conversation, list(caps)
        self.seq = 0
        self.turn = "idle"
        self.writers = []
        self.injected = []
        self.delivered = []

    async def start(self):
        self.server = await asyncio.start_unix_server(self.handle, self.path)

    def event(self, type_, data=None, conversation=None):
        self.seq += 1
        frame = {"event": {"id": f"e{self.seq}", "seq": self.seq, "type": type_, "session": SESSION,
                           "conversationId": conversation or self.conversation, "at": "2026-12-23T20:00:00Z",
                           "data": data or {}}}
        for w in self.writers:
            w.write((json.dumps(frame) + "\n").encode())

    async def handle(self, reader, writer):
        with contextlib.suppress(ConnectionError):  # the link may hang up first
            await self.serve(reader, writer)

    async def serve(self, reader, writer):
        self.writers.append(writer)
        while line := await reader.readline():
            f = json.loads(line)
            op, rid = f["op"], f["requestId"]
            result = {}
            if op == "hello":
                result = {"adapterId": "claude-code", "adapterRevision": 1, "bridgeVersion": "1.0.0",
                          "session": SESSION, "capabilities": self.caps}
            elif op == "snapshot":
                result = {"seq": self.seq, "conversationId": self.conversation, "title": None, "model": "opus",
                          "profile": None, "cwd": "/work/repo", "ready": True, "turn": self.turn, "attention": []}
            elif op == "subscribe":
                result = {"seq": self.seq, "gap": False}
            elif op == "injectContext":
                self.injected.append(f["args"])
                result = {"accepted": True}
            elif op == "deliver":
                self.delivered.append({**f["args"], "conversationId": f.get("conversationId")})
                result = {"deliveryId": f"d{len(self.delivered)}", "state": "queued", "conversationId": None}
            writer.write((json.dumps({"requestId": rid, "ok": True, "result": result}) + "\n").encode())
            await writer.drain()


async def until(pred, timeout=5.0):
    for _ in range(int(timeout / 0.02)):
        if pred():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


@pytest.fixture
def store():
    return Store(Database(":memory:"))


async def test_bridge_reports_sessions_turns_and_delivers_wakes(store, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "NOTICE_EVERY", 0.1)
    folder = ["/work/a"]
    monkeypatch.setattr(bridge.procs, "cwd", lambda pid: folder[0] if pid == 4242 else None)
    binding = FakeBinding(str(tmp_path / "s1.sock"))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        link = bridge.SessionLink(record, http, "testhost")
        task = asyncio.ensure_future(link.run())

        # Attach: the conversation becomes a Relay participant, with the identity in its context.
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        pid = store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"]
        p = store.get_participant(pid)
        assert (p["harness"], p["host"], p["model"]) == ("claude-code", "testhost", "opus")
        await until(lambda: len(binding.injected) == 2)
        assert binding.injected.pop(0) == {"key": "relay.attention", "content": None, "scope": "nextTurn"}  # none is open
        assert binding.injected[0]["key"] == "relay.inbox" and binding.injected[0]["scope"] == "nextAction"

        binding.event("model.changed", {"model": "opus-next"})
        await until(lambda: store.get_participant(pid)["model"] == "opus-next")

        await until(lambda: store.get_participant(pid)["directory"] == "/work/a")
        folder[0] = "/work/b"
        await until(lambda: store.get_participant(pid)["directory"] == "/work/b")

        # A turn holds wakes; its end releases them, delivered through the binding.
        binding.event("turn.started")
        await until(lambda: store._one("SELECT turn_busy_at FROM participants WHERE id = ?", (pid,))["turn_busy_at"])
        sender = store.session_start("claude-code", "testhost", "other", "startup", [9], cwd="/x")["participant_id"]
        store.register_shim("claude-code", "testhost", [9])
        store.send_dm(Caller(sender), pid, "can you look at the parser?")
        await asyncio.sleep(0.3)
        assert binding.delivered == []
        binding.event("turn.completed")
        await until(lambda: binding.delivered, timeout=8)
        assert binding.delivered[0]["mode"] == "immediate" and binding.delivered[0]["conversationId"] == "conv-1"

        # A /clear moves the binding to a new conversation: a new Relay identity.
        binding.conversation = "conv-2"
        binding.event("conversation.changed", {"conversationId": "conv-2", "previousConversationId": "conv-1",
                                               "reason": "clear"}, conversation="conv-2")
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-2'"))
        assert store._one("SELECT ended_at FROM harness_sessions WHERE session_id = 'conv-1'")["ended_at"]

        # The session ends: Relay hears it and the link stops.
        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": True},
                      conversation="conv-2")
        await asyncio.wait_for(task, 5)
        assert store._one("SELECT ended_at FROM harness_sessions WHERE session_id = 'conv-2'")["ended_at"]
    binding.server.close()


async def test_without_inject_context_no_notice_is_attempted(store, tmp_path):
    binding = FakeBinding(str(tmp_path / "s1.sock"), caps=("deliver",))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "pi", "socket": binding.path, "harnessPid": 4243,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        task = asyncio.ensure_future(bridge.SessionLink(record, http, "h").run())
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        await asyncio.sleep(0.2)
        assert binding.injected == []
        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": False})
        await asyncio.wait_for(task, 5)
    binding.server.close()


async def test_wake_receipts_are_recorded_and_a_failed_delivery_unreads_the_posts(store, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "NOTICE_EVERY", 0.1)
    binding = FakeBinding(str(tmp_path / "s1.sock"))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        task = asyncio.ensure_future(bridge.SessionLink(record, http, "testhost").run())
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        pid = store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"]
        sender = store.session_start("claude-code", "testhost", "other", "startup", [9], cwd="/x")["participant_id"]
        store.register_shim("claude-code", "testhost", [9])
        await asyncio.sleep(0.2)  # let the bridge's long poll register as a listener
        store.post_to_channel(Caller(sender), "#general", f"@{pid} is the parser fixed?")
        await until(lambda: binding.delivered, timeout=8)
        await until(lambda: store._one("SELECT transport_state FROM wakes WHERE participant_id = ?", (pid,))["transport_state"])
        w = store._one("SELECT * FROM wakes WHERE participant_id = ?", (pid,))
        assert (w["transport"], w["delivery_id"], w["transport_state"]) == ("bridge", "d1", "queued")
        assert store._one("SELECT read_at FROM mentions WHERE participant_id = ?", (pid,))["read_at"] is not None

        binding.event("delivery.updated", {"deliveryId": "d1", "state": "failed", "conversationId": None,
                                           "reason": {"code": "wrong_conversation", "message": "switched"}})
        await until(lambda: store._one("SELECT transport_state FROM wakes WHERE participant_id = ?", (pid,))["transport_state"] == "failed")
        assert store._one("SELECT read_at FROM mentions WHERE participant_id = ?", (pid,))["read_at"] is None
        # (The link's own notice loop may already have announced it, so ask for the post itself.)
        assert "is the parser fixed?" in store.get_unread(Caller(pid))[0]["transcript"]

        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": True})
        await asyncio.wait_for(task, 5)
    binding.server.close()


@pytest.mark.markdown
async def test_a_dm_result_follows_the_wake_and_a_late_failure_reaches_the_sender(store, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "NOTICE_EVERY", 0.1)
    binding = FakeBinding(str(tmp_path / "s1.sock"))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        task = asyncio.ensure_future(bridge.SessionLink(record, http, "testhost").run())
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        pid = store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"]
        store.session_start("claude-code", "testhost", "other", "startup", [9], cwd="/x")
        token = store.register_shim("claude-code", "testhost", [9])["token"]
        auth = {"authorization": f"Bearer {token}", "x-relay-tool": "send_dm"}
        await asyncio.sleep(0.2)

        async def send():
            return asyncio.ensure_future(http.post("/v1/dms", json={"recipient_id": pid, "body": "x"}, headers=auth))

        # The turn event proves it arrived, whichever of it and the receipt comes first.
        sent = await send()
        await until(lambda: len(binding.delivered) == 1, timeout=8)
        binding.event("turn.started", {"origin": "delivery", "deliveryId": "d1"})
        text = (await sent).json()
        assert "Wake: delivered" in text and "Turn started: yes" in text
        binding.event("turn.completed")

        # Another turn starting proves nothing about the next wake, which then fails after the answer.
        monkeypatch.setattr("relay.api.WAKE_WAIT", 0.0)
        text = (await (await send())).json()
        assert "Wake: pending" in text or "Wake: queued" in text or "Wake: batched" in text
        await until(lambda: len(binding.delivered) == 2, timeout=8)
        assert "failures" not in store.inbox_notice("claude-code", "other", split=True)
        binding.event("delivery.updated", {"deliveryId": "d2", "state": "failed", "reason": {"code": "x", "message": "session ended"}})
        await until(lambda: store._one("SELECT transport_state s FROM wakes ORDER BY id DESC")["s"] == "failed")
        said = store.inbox_notice("claude-code", "other", split=True)
        assert said["context"] is None and "The wake failed. Session ended." in said["failures"] and pid in said["failures"]
        assert "failures" not in store.inbox_notice("claude-code", "other", split=True)  # told once

        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": True})
        await asyncio.wait_for(task, 5)
    binding.server.close()


@pytest.mark.parametrize("news", ["failed", "started"])
@pytest.mark.parametrize("when", ["before the receipt", "while Relay is told"])
async def test_news_of_a_delivery_that_beats_its_receipt_is_not_lost(store, tmp_path, monkeypatch, news, when):
    binding = FakeBinding(str(tmp_path / "s1.sock"))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        link = bridge.SessionLink(record, http, "testhost")

        async def tell():
            if news == "failed":
                binding.event("delivery.updated", {"deliveryId": "d1", "state": "failed",
                                                   "reason": {"code": "x", "message": "session ended"}})
            else:
                binding.event("turn.started", {"origin": "delivery", "deliveryId": "d1"})
            await asyncio.sleep(0.3)  # the link has handled it by now

        report = link._report

        async def slow_report(conv, wake_ids, *args, **kw):
            if wake_ids and when == "while Relay is told":
                await tell()
            await report(conv, wake_ids, *args, **kw)

        monkeypatch.setattr(link, "_report", slow_report)
        task = asyncio.ensure_future(link.run())
        await until(lambda: link.binding is not None and link.conversation is not None)
        if when == "before the receipt":
            deliver = link.binding.deliver

            async def slow_deliver(*args, **kw):
                receipt = await deliver(*args, **kw)
                await tell()
                return receipt

            monkeypatch.setattr(link.binding, "deliver", slow_deliver)
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        pid = store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"]
        sender = store.session_start("claude-code", "testhost", "other", "startup", [9], cwd="/x")["participant_id"]
        store.register_shim("claude-code", "testhost", [9])
        store.send_dm(Caller(sender), pid, "x")
        want = "failed" if news == "failed" else "delivered"
        await until(lambda: store._one("SELECT transport_state s FROM wakes ORDER BY id DESC")["s"] == want)
        assert link._early == {} and link._deliveries == {}
        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": True})
        await asyncio.wait_for(task, 5)
    binding.server.close()


async def test_the_log_says_how_each_wake_ended(caplog, monkeypatch):
    caplog.set_level("INFO", logger="relay.bridge")
    link = bridge.SessionLink({"session": SESSION, "adapterId": "claude-code", "socket": "", "harnessPid": 1}, None, "h")

    async def report(*args, **kw):
        pass

    monkeypatch.setattr(link, "_report", report)
    for did in ("d1", "d2", "d3"):
        link._deliveries[did], link._unconfirmed[did] = "c", ("c", 0.0 if did == "d3" else 1e12)
    await link._news("d1", "uncertain", "")  # handed over, nothing to say yet
    await link._news("d1", "delivered", "", turn_started=True)
    await link._news("d2", "failed", "session ended")
    link._log_unconfirmed()
    link._log_unconfirmed()  # said once
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "wake for c: delivered, turn started [d1]"),
        ("WARNING", "wake for c: failed (session ended) [d2]"),
        ("WARNING", "wake for c: not confirmed after 60 s, may not have been read [d3]"),
    ]


async def test_a_wake_queued_behind_a_long_turn_is_not_called_unconfirmed(caplog, monkeypatch):
    caplog.set_level("WARNING", logger="relay.bridge")
    link = bridge.SessionLink({"session": SESSION, "adapterId": "claude-code", "socket": "", "harnessPid": 1}, None, "h")
    now = [1000.0]
    monkeypatch.setattr(bridge.time, "monotonic", lambda: now[0])
    await link._turn("start")
    link._unconfirmed["d1"] = ("c", now[0] + bridge.CONFIRM_WAIT)
    for _ in range(20):  # a turn of ten minutes
        now[0] += 30
        link._log_unconfirmed()
    assert caplog.records == []
    await link._turn("end")
    now[0] += bridge.CONFIRM_WAIT - 1
    link._log_unconfirmed()
    assert caplog.records == []  # the wait starts when the turn ends
    now[0] += 1
    link._log_unconfirmed()
    assert [r.getMessage() for r in caplog.records] == ["wake for c: not confirmed after 60 s, may not have been read [d1]"]


async def test_a_binding_that_cannot_deliver_is_reported_as_unverified(store, tmp_path):
    binding = FakeBinding(str(tmp_path / "s1.sock"), caps=("injectContext",))
    await binding.start()
    app = create_app(store, sweep_interval=0, switchboard_url=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay") as http:
        record = {"session": SESSION, "adapterId": "codex", "socket": binding.path, "harnessPid": 4243,
                  "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}
        task = asyncio.ensure_future(bridge.SessionLink(record, http, "h").run())
        await until(lambda: store._one("SELECT * FROM harness_sessions WHERE session_id = 'conv-1'"))
        p = store._one("SELECT * FROM participants WHERE harness = 'codex'")
        assert p["wake_problem"] == "adapter unverified" and p["wake_listener_at"] is None
        binding.event("session.ended", {"reason": "exit", "exitCode": 0, "signal": None, "hadActivity": False})
        await asyncio.wait_for(task, 5)
    binding.server.close()


def test_a_listener_wake_counts_as_delivered(store):
    a = store.session_start("claude-code", "h", "sa", "startup", [1], cwd="/x")["participant_id"]
    b = store.session_start("claude-code", "h", "sb", "startup", [2], cwd="/x")["participant_id"]
    for n in (1, 2):
        store.register_shim("claude-code", "h", [n])
    store.wake_check("claude-code", "sb")
    store.send_dm(Caller(a), b, "now")
    assert store.wake_check("claude-code", "sb")["wake"]
    w = store._one("SELECT * FROM wakes WHERE participant_id = ?", (b,))
    assert (w["transport"], w["transport_state"]) == ("listener", "delivered")


def test_a_shim_vouched_for_by_the_bridge_binds_to_that_conversation():
    from relay.db import Database
    from relay.store import Store

    store = Store(Database(":memory:"))
    a = store.session_start("claude-code", "h", "conv-a", "startup", [500], cwd="/x")["participant_id"]
    store.session_start("claude-code", "h", "conv-b", "startup", [600], cwd="/x")
    # Its process chain alone matches nothing; the binding's word is enough.
    reg = store.register_shim("claude-code", "h", [999, 1], bridge_conversation="conv-a", bridge_harness_pid=999)
    assert reg["participant_id"] == a
    # An unknown conversation falls back to the usual matching (nothing here).
    assert store.register_shim("claude-code", "h", [777, 1], bridge_conversation="nope")["participant_id"] is None


def test_switchboard_task_sessions_are_never_linked():
    from relay.bridge import linkable

    own = {"launchedBy": "self", "session": {"id": "self-1"}}
    launched = {"launchedBy": "caller", "session": {"id": "sb-7"}}
    task = {"launchedBy": "caller", "session": {"id": "sb-task"}}
    assert linkable(own, None)
    assert linkable(launched, {"sb-7"}) and not linkable(task, {"sb-7"})
    assert not linkable(launched, None)  # the list couldn't be read: wait


async def test_a_notice_the_binding_did_not_take_is_shown_later(store, monkeypatch):
    """Relay gives each notice once; a failed injectContext must not lose it, nor show it elsewhere."""
    shown, fail = [], True

    class Binding:
        async def inject_context(self, key, text, scope):
            if fail:
                raise bridge.BridgeError("timeout", "no answer")
            if key == "relay.inbox":
                shown.append(text)

    link = bridge.SessionLink({"adapterId": "claude-code"}, None, "h")
    link.binding, link.scope, link.conversation = Binding(), "nextAction", "c1"
    answers = [{"context": "1 unread"}, {"context": None}, {"context": None}]

    async def post(path, body):
        return answers.pop(0)

    monkeypatch.setattr(link, "_post", post)
    with pytest.raises(bridge.BridgeError):
        await link._notice()
    fail = False
    await link._notice()
    await link._notice()
    assert shown == ["1 unread"]

    link._unshown = ("c1", "old conversation's")
    link.conversation, answers[:] = "c2", [{"context": None}]
    await link._notice()
    assert shown == ["1 unread"] and link._unshown is None


async def test_an_open_attention_request_lies_ready_between_turns_only(store, tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "NOTICE_EVERY", 0.05)
    binding = FakeBinding(str(tmp_path / "s9.sock"))
    await binding.start()
    kept = lambda: [i for i in binding.injected if i["key"] == "relay.attention"]  # noqa: E731
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store, sweep_interval=0, switchboard_url=None)),
                                 base_url="http://relay") as http:
        link = bridge.SessionLink({"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                                   "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}, http, "testhost")
        task = asyncio.ensure_future(link.run())
        await until(kept)
        await asyncio.sleep(0.2)
        assert [i["content"] for i in kept()] == [None]  # nothing is open: takes back what an earlier link left
        binding.injected.clear()
        me = Caller(store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"])
        binding.event("turn.started")
        await until(lambda: link._busy)
        store.request_attention(me, "Restart?")
        await asyncio.sleep(0.2)
        assert kept() == []  # it would come after a tool call of this turn
        binding.event("turn.completed")
        await until(kept)
        await asyncio.sleep(0.2)
        assert len(kept()) == 1 and "Restart?" in kept()[0]["content"] and kept()[0]["scope"] == "nextTurn"
        binding.event("turn.started")
        await until(lambda: link._busy)
        store.clear_attention(me)
        binding.event("turn.completed")
        await until(lambda: len(kept()) == 2)
        assert kept()[1]["content"] is None  # in case the last one was put there too late for its turn
        rid = store.request_attention(me, "Merge?")["id"]
        await until(lambda: len(kept()) == 3)
        store.dismiss_attention(rid)
        await until(lambda: binding.delivered, timeout=8)
        assert kept()[-1]["content"] is None and "dismissed" in binding.delivered[0]["content"]
        # A request that closes while relay-bridge is away: the next link takes its reminder back.
        store.request_attention(me, "Push?")
        await until(lambda: "Push?" in str(kept()[-1]["content"]))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        store.clear_attention(me)
        task = asyncio.ensure_future(bridge.SessionLink(link.record, http, "testhost").run())
        await until(lambda: kept()[-1]["content"] is None)
        task.cancel()
    binding.server.close()


@pytest.mark.parametrize("turn", ["busy", "idle"])
async def test_wakes_are_held_from_the_first_turn_after_connecting(store, tmp_path, turn):
    """Nothing has ended a turn yet: it was under way at the connection (busy), or is the first since (idle)."""
    binding = FakeBinding(str(tmp_path / "s8.sock"))
    binding.turn = turn
    await binding.start()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store, sweep_interval=0, switchboard_url=None)),
                                 base_url="http://relay") as http:
        link = bridge.SessionLink({"session": SESSION, "adapterId": "claude-code", "socket": binding.path, "harnessPid": 4242,
                                   "started": "2026-12-23T20:00:00Z", "launchedBy": "self"}, http, "testhost")
        task = asyncio.ensure_future(link.run())
        await until(lambda: binding.injected)
        pid = store._one("SELECT participant_id FROM harness_sessions WHERE session_id = 'conv-1'")["participant_id"]
        if turn == "idle":
            binding.event("turn.started")
        await until(lambda: store.get_participant(pid) and store._one("SELECT turn_busy_at FROM participants WHERE id = ?", (pid,))[0])
        sender = store.session_start("claude-code", "testhost", "other", "startup", [9], cwd="/x")["participant_id"]
        store.register_shim("claude-code", "testhost", [9])
        for text in ("one", "two"):
            store.send_dm(Caller(sender), pid, text)
        await asyncio.sleep(1)
        assert binding.delivered == []
        binding.event("turn.completed")
        await until(lambda: binding.delivered, timeout=8)
        await asyncio.sleep(0.3)
        assert len(binding.delivered) == 1  # both in one wake
        task.cancel()
    binding.server.close()
