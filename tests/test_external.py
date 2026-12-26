"""External agents: the token, the WebSocket contract (spoken here without the client package) and /mcp."""

import contextlib
import json
import sqlite3
import threading
import time

import pytest
import httpx
import uvicorn
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Store

HELLO = {"type": "hello", "contract": 1, "host": "box", "model": "local-30b"}


@pytest.fixture
def store():
    return Store(Database(":memory:"))


@contextlib.contextmanager
def serving(store, port=0):
    """A real Relay server: closing and losing connections can't be tried on a pretend one."""
    server = uvicorn.Server(uvicorn.Config(create_app(store, switchboard_url=None), host="127.0.0.1", port=port,
                                           log_level="error", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(5)
        assert not thread.is_alive(), "the server didn't stop"


@pytest.fixture
def http(store):
    with serving(store) as url, httpx.Client(base_url=url) as c:
        yield c


def external(http, name="Tern"):
    out = http.post("/ui/external", json={"username": name, "application": "Logs"}).json()
    return out["participant"]["id"], out["token"]


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    return pid


class Socket:
    def __init__(self, ws):
        self.ws = ws

    def send_json(self, data):
        self.ws.send(json.dumps(data))

    def receive_json(self):
        return json.loads(self.ws.recv(timeout=5))


@contextlib.contextmanager
def socket(http, token):
    url = str(http.base_url).replace("http", "ws", 1).rstrip("/") + "/v1/agent"
    with connect(url, additional_headers={"authorization": f"Bearer {token}"}) as ws:
        yield Socket(ws)


def hello(ws, **more):
    ws.send_json({**HELLO, **more})
    ready = ws.receive_json()
    assert ready["type"] == "ready"
    return ready


def until(check, seconds=5):
    end = time.time() + seconds
    while not (out := check()):
        assert time.time() < end, "never happened"
        time.sleep(0.02)
    return out


def rpc(http, token, method, params=None, **headers):
    return http.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                     headers={"authorization": f"Bearer {token}", "accept": "application/json, text/event-stream", **headers})


def test_the_token_is_stored_hashed_and_shown_once(http, store):
    pid, token = external(http)
    assert token not in str([dict(r) for r in store._all("SELECT * FROM participants")])
    assert token not in http.get("/ui/state").text and token not in http.get("/ui/log").text
    assert store.authenticate(token).participant_id == pid
    p = store.get_participant(pid)
    assert (p["username"], p["application"], p["harness"], p["status"]) == ("Tern", "Logs", "external", "offline")
    assert http.post("/ui/external", json={"username": "tern"}).status_code == 409


def test_nobody_can_ask_for_a_token_by_name_any_more(http):
    assert http.post("/v1/apps", json={"app_key": "Tern", "description": "x"}).status_code in (404, 405)


def test_it_is_online_while_connected_and_woken_one_batch_at_a_time(http, store):
    pid, token = external(http)
    a, b = agent(store, 1), agent(store, 2)
    with socket(http, token) as ws:
        ready = hello(ws)
        assert ready["contract"] == 1 and ready["self"]["username"] == "Tern"
        p = store.get_participant(pid)
        assert (p["status"], p["wake_problem"], p["host"], p["model"]) == ("online", None, "box", "local-30b")
        sent = store.send_dm(Caller(a), pid, "Is the mailer failing?")
        assert sent["message"]["granted_delivery"] == "immediate"
        wake = ws.receive_json()
        assert wake["type"] == "wake" and wake["message_ids"] == [sent["message"]["id"]] and "## New direct message" in wake["text"]
        assert store.wake_reports(sent["message"]["id"])[0]["status"] == "queued"
        ws.send_json({"type": "wake.received", "id": wake["id"]})
        until(lambda: store.wake_reports(sent["message"]["id"])[0]["turn_started"])
        assert store.wake_reports(sent["message"]["id"])[0]["status"] == "delivered"
        more = [store.send_dm(Caller(x), pid, "and this?")["message"]["id"] for x in (a, b)]
        time.sleep(1.3)
        assert store.wake_reports(more[0])[0]["status"] == "batched"
        ws.send_json({"type": "turn.ended"})
        assert ws.receive_json()["message_ids"] == more
    until(lambda: store.get_participant(pid)["status"] == "offline")


def test_an_unconfirmed_wake_comes_again_with_the_same_id(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    with socket(http, token) as ws:
        hello(ws)
        first = store.send_dm(Caller(a), pid, "one")["message"]["id"]
        wake = ws.receive_json()
    until(lambda: store.get_participant(pid)["status"] == "offline")
    second = store.send_dm(Caller(a), pid, "two")["message"]["id"]  # while it is away
    with socket(http, token) as ws:
        hello(ws, resume=True)
        assert ws.receive_json() == wake
        ws.send_json({"type": "wake.received", "id": wake["id"]})
        ws.send_json({"type": "turn.ended"})
        assert ws.receive_json()["message_ids"] == [second] and wake["message_ids"] == [first]


def test_a_restarted_program_is_woken_for_all_unread_and_a_reconnected_one_is_not(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    with socket(http, token) as ws:
        hello(ws)
        mid = store.send_dm(Caller(a), pid, "one")["message"]["id"]
        ws.send_json({"type": "wake.received", "id": ws.receive_json()["id"]})
        until(lambda: store.wake_reports(mid)[0]["status"] == "delivered")
    until(lambda: store.get_participant(pid)["status"] == "offline")
    with socket(http, token) as ws:
        hello(ws, resume=True)
        time.sleep(1.3)
        assert store._one("SELECT COUNT(*) FROM external_wakes")[0] == 0
    until(lambda: store.get_participant(pid)["status"] == "offline")
    with socket(http, token) as ws:
        hello(ws)
        assert ws.receive_json()["message_ids"] == [mid]
    assert store._one("SELECT COUNT(*) FROM wakes")[0] == 1  # still one towards the sender's limit


def test_mentions_and_acknowledgements_reach_it(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    with socket(http, token) as ws:
        hello(ws)
        store.post_to_channel(Caller(a), "general", "@Tern the mailer is down")
        wake = ws.receive_json()
        assert "the mailer is down" in wake["text"]
        ws.send_json({"type": "wake.received", "id": wake["id"]})
        ws.send_json({"type": "turn.ended"})
        mine = store.send_dm(Caller(pid), a, "Looking")["message"]["id"]
        store.ack_message(Caller(a), mine)
        assert "message.acknowledged" in ws.receive_json()["text"]


def test_a_wake_is_not_sent_again_once_its_channel_is_out_of_reach(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    with socket(http, token) as ws:
        hello(ws)
        store.post_to_channel(Caller(a), "general", "@Tern the old plan")
        ws.receive_json()
    until(lambda: store.get_participant(pid)["status"] == "offline")
    store.set_channel_override("general", "participant", pid, "channel.view", "deny", actor=HUMAN_ID)
    with socket(http, token) as ws:
        hello(ws, resume=True)
        mid = store.send_dm(Caller(a), pid, "hello")["message"]["id"]
        wake = ws.receive_json()
        assert wake["message_ids"] == [mid] and "the old plan" not in wake["text"]


def test_a_second_connection_takes_over(http, store):
    pid, token = external(http)
    with socket(http, token) as one:
        hello(one)
        with socket(http, token) as two:
            hello(two)
            with pytest.raises(ConnectionClosed) as e:
                one.receive_json()
            assert e.value.rcvd.code == 4409
            time.sleep(0.2)
            assert store.get_participant(pid)["status"] == "online"


def test_a_new_token_and_removal_end_the_connection(http, store):
    pid, token = external(http)
    with socket(http, token) as ws:
        hello(ws)
        new = http.post(f"/ui/external/{pid}/token").json()["token"]
        with pytest.raises(ConnectionClosed) as e:
            ws.receive_json()
        assert e.value.rcvd.code == 4401
    assert rpc(http, token, "tools/list").status_code == 401
    with socket(http, new) as ws:
        hello(ws)
        assert http.delete(f"/ui/external/{pid}").status_code == 200
        with pytest.raises(ConnectionClosed) as e:
            ws.receive_json()
        assert e.value.rcvd.code == 4401
    assert store.get_participant(pid)["status"] == "archived" and rpc(http, new, "tools/list").status_code == 401
    assert http.post(f"/ui/external/{pid}/token").status_code == 404


def test_refused_connections(http, store):
    agent(store, 1)
    shim = store.register_shim("claude-code", "h", [101])["token"]
    for token in ("", "wrong", shim):
        with pytest.raises(InvalidStatus) as e, socket(http, token):
            pass
        assert e.value.response.status_code == 401
    _, token = external(http)
    for bad in ({**HELLO, "contract": 2}, {"type": "wake.received"}):
        with socket(http, token) as ws:
            ws.send_json(bad)
            assert ws.receive_json()["code"] == "unsupported_contract"
    with socket(http, token) as ws:
        hello(ws)
        ws.send_json({"type": "something.new"})
        assert ws.receive_json()["code"] == "unknown_type"
        ws.send_json([])
        assert ws.receive_json()["code"] == "bad_message"


def test_mcp_offers_the_shims_tools_as_the_tokens_owner(http, store):
    from relay import shim

    (one, t1), (two, t2) = external(http, "Tern"), external(http, "Iris")
    init = rpc(http, t1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "x", "version": "1"}},
               host="relay.example.ts.net").json()["result"]
    assert init["instructions"] == shim.INSTRUCTIONS
    tools = rpc(http, t1, "tools/list").json()["result"]["tools"]
    assert "send_dm" in {t["name"] for t in tools} and all(t["description"] and t["inputSchema"] for t in tools)
    out = rpc(http, t1, "tools/call", {"name": "send_dm", "arguments": {"recipient_id": two, "message": "hi"}}).json()["result"]
    assert not out.get("isError") and two in out["content"][0]["text"]
    assert "hi" in rpc(http, t2, "tools/call", {"name": "get_unread_messages", "arguments": {}}).json()["result"]["content"][0]["text"]
    out = rpc(http, t1, "tools/call", {"name": "ack_message", "arguments": {"message_id": 999}}).json()["result"]
    assert out["isError"] and "999" in out["content"][0]["text"]
    log = [e["path"] for e in store and http.get("/ui/log").json()["entries"]]
    assert "/v1/dms" in log and "/mcp" not in log


def test_mcp_refuses_before_mcp(http):
    r = rpc(http, "wrong", "tools/list")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"
    _, token = external(http)
    assert http.get("/mcp", headers={"authorization": f"Bearer {token}"}).status_code == 405


def test_notice_between_steps(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    auth = {"authorization": f"Bearer {token}"}
    assert http.post("/v1/agent/notice", headers=auth).json() == {"text": None}
    store.send_dm(Caller(a), pid, "one")
    assert "waiting" in http.post("/v1/agent/notice", headers=auth).json()["text"]
    assert http.post("/v1/agent/notice", headers=auth).json() == {"text": None}
    assert http.post("/v1/agent/notice").status_code == 401


def test_a_long_turn_keeps_wakes_waiting(http, store):
    pid, token = external(http)
    a = agent(store, 1)
    with socket(http, token) as ws:
        hello(ws, busy=True)
        with store.tx() as c:
            c.execute("UPDATE participants SET turn_busy_at = turn_busy_at - 3600 WHERE id = ?", (pid,))
        time.sleep(1.3)
        mid = store.send_dm(Caller(a), pid, "one")["message"]["id"]
        time.sleep(1.3)
        assert store.wake_reports(mid)[0]["status"] == "batched"
        ws.send_json({"type": "turn.ended"})
        assert ws.receive_json()["message_ids"] == [mid]


def test_old_databases_get_the_table(tmp_path):
    path = str(tmp_path / "r.db")
    Database(path).close()
    c = sqlite3.connect(path); c.execute("DROP TABLE external_wakes"); c.close()
    db = Database(path)
    assert db.conn.execute("SELECT COUNT(*) FROM external_wakes").fetchone()[0] == 0


def test_a_program_learns_who_sent_a_message_and_only_of_messages_it_may_see(store):
    pid, a, b = store.create_external("Tern")["participant"]["id"], agent(store, 1), agent(store, 2)
    store.set_username(a, "iris")
    dm = store.send_dm(Caller(pid), a, "Disk is full")["message"]["id"]
    reply = store.send_dm(Caller(a), pid, "Fixed", reply_to=dm)["message"]["id"]
    post = store.post_to_channel(Caller(b), "general", "@Tern really?")["message"]["id"]
    assert store.message_facts([post, reply]) == [
        {"message_id": reply, "sender_id": a, "sender_username": "iris", "channel": None, "reply_to": dm, "acknowledgements": [], "files": []},
        {"message_id": post, "sender_id": b, "sender_username": None, "channel": "#general", "reply_to": None, "acknowledgements": [], "files": []}]
    token = store.new_external_token(pid)["token"]
    other = store.send_dm(Caller(a), b, "private")["message"]["id"]
    with serving(store) as url:
        def get(mid):
            return httpx.post(f"{url}/mcp", headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_message", "arguments": {"message_id": mid}}}).json()["result"]
        assert get(reply)["structuredContent"]["sender_id"] == a
        assert get(other)["isError"] and get(other)["structuredContent"] == {"failure": "refused"}
