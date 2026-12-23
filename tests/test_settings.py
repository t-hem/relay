import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import IMMEDIATE_PER_SENDER, Caller, NotFound, RelayError, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, conv, listening=True):
    """An online agent whose immediate-delivery listener is polling."""
    pid = store.session_start("claude-code", "h", conv, "startup", [900], cwd="/x")["participant_id"]
    store.session_heartbeat("claude-code", conv)
    if listening:
        store.wake_check("claude-code", conv)
    return pid


def me(pid):
    return Caller(participant_id=pid)


def reached(store, msg_id):
    with store.tx() as c:
        return {r["participant_id"]: (r["reason"], r["granted_delivery"])
                for r in c.execute("SELECT * FROM mentions WHERE message_id = ?", (msg_id,))}


def test_settings_validate_and_change_at_once(store):
    a = agent(store, "c1")
    assert store.get_channel("general")["settings"] == {"receive_immediate": [], "send_immediate": [],
                                                       "context_messages": 10, "context_minutes": 30}
    assert store.set_channel_setting("general", "context_messages", value=3)["settings"]["context_messages"] == 3
    for bad in (-1, 51, "5", True, None):
        with pytest.raises(RelayError):
            store.set_channel_setting("general", "context_messages", value=bad)
    assert store.set_channel_setting("general", "receive_immediate", [a, a])["settings"]["receive_immediate"] == [a]
    with pytest.raises(NotFound):
        store.set_channel_setting("general", "receive_immediate", ["agt_nobody"])
    with pytest.raises(NotFound):
        store.set_channel_setting("general", "no_such_setting", [])


def test_always_receive_gets_every_general_post_as_immediate(store):
    sender, rec, other = agent(store, "c1"), agent(store, "c2"), agent(store, "c3")
    store.set_channel_setting("general", "receive_immediate", [rec])
    msg = store.post_to_channel(me(sender), "#general", "plain post, no mentions")["message"]
    assert reached(store, msg["id"]) == {rec: ("always_receive", "immediate")}
    wake = store.wake_check("claude-code", "c2")["wake"]
    assert "plain post, no mentions" in wake and "mentions you" not in wake
    assert store.wake_check("claude-code", "c3")["wake"] is None
    # An @mention keeps its own reason and wording.
    msg = store.post_to_channel(me(sender), "#general", f"hey @{rec}")["message"]
    assert reached(store, msg["id"]) == {rec: ("mention", "immediate")}
    # Off again: plain posts reach nobody.
    store.set_channel_setting("general", "receive_immediate", [])
    msg = store.post_to_channel(me(sender), "#general", "quiet")["message"]
    assert reached(store, msg["id"]) == {}


def test_always_send_reaches_every_online_agent(store):
    sender, a, b = agent(store, "c1"), agent(store, "c2"), agent(store, "c3", listening=False)
    gone = agent(store, "c4")
    store.session_end("claude-code", "c4", had_activity=True)
    store.set_channel_setting("general", "send_immediate", [sender])
    msg = store.post_to_channel(me(sender), "#general", "everyone look")["message"]
    got = reached(store, msg["id"])
    assert got[a] == ("always_send", "immediate")
    assert got[b] == ("always_send", "normal")  # not listening: in its inbox instead
    assert gone not in got and sender not in got
    notice = store.inbox_notice("claude-code", "c3")["context"]
    assert "1 post in #general" in notice
    # Only #general.
    with store.tx() as c:
        c.execute("INSERT INTO conversations (kind, name, created_at) VALUES ('channel', 'other', 0)")
    msg = store.post_to_channel(me(sender), "#other", "elsewhere")["message"]
    assert reached(store, msg["id"]) == {}


def test_configured_delivery_skips_only_the_senders_overall_limit(store):
    sender = agent(store, "c0")
    others = [agent(store, f"c{i}") for i in range(1, IMMEDIATE_PER_SENDER + 3)]
    store.set_channel_setting("general", "send_immediate", [sender])
    msg = store.post_to_channel(me(sender), "#general", "all hands")["message"]
    assert all(g == ("always_send", "immediate") for g in reached(store, msg["id"]).values())
    for _ in range(5):  # the per-recipient limit still applies
        msg = store.post_to_channel(me(sender), "#general", "again")["message"]
    assert reached(store, msg["id"])[others[0]][1] == "normal"


def test_thomas_can_be_an_always_sender(store):
    a = agent(store, "c1")
    store.set_channel_setting("general", "send_immediate", ["thomas"])
    msg = store.post_to_channel(Caller(participant_id="thomas"), "#general", "hi all")["message"]
    assert reached(store, msg["id"]) == {a: ("always_send", "immediate")}


def test_delete_participants_removes_everything_that_points_at_them(store):
    keep, old = agent(store, "c1"), agent(store, "c2")
    store.send_dm(me(old), keep, "dm from old")
    store.send_dm(me(keep), old, "dm to old")
    store.post_to_channel(me(old), "#general", f"post by old @{keep}")
    store.post_to_channel(me(keep), "#general", "post by keep")
    store.set_channel_setting("general", "receive_immediate", [old, keep])
    with pytest.raises(RelayError, match="online"):
        store.delete_participants([old])
    store.session_end("claude-code", "c2", had_activity=True)
    with pytest.raises(RelayError, match="not an agent"):
        store.delete_participants(["thomas"])
    assert store.delete_participants([old]) == {"participants": 1, "messages": 3, "conversations": 1}
    with pytest.raises(NotFound):
        store.get_participant(old)
    assert store.get_channel("general")["settings"]["receive_immediate"] == [keep]
    assert [m["body"] for m in store.history(me(keep), "#general")] == ["post by keep"]
    assert store.get_unread(me(keep)) == []


def test_delete_refuses_kept_active_agents(store):
    pid = agent(store, "c1")
    store.session_end("claude-code", "c1", had_activity=True)
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_agent = 'claude' WHERE id = ?", (pid,))
    store.set_keep_active(pid, True)
    with pytest.raises(RelayError, match="kept active"):
        store.delete_participants([pid])


def test_requests_and_wakes_are_logged_without_secrets():
    store = Store(Database(":memory:"))
    app = create_app(store, switchboard_url=None)
    with TestClient(app) as http:
        a = http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [100]}).json()
        b = http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [200]}).json()
        for sid, anc in (("sa", [900, 100]), ("sb", [901, 200])):
            http.post("/v1/sessions/start", json={"harness": "claude-code", "host": "h", "session_id": sid,
                                                  "ancestors": anc})
        ha, hb = ({"Authorization": f"Bearer {x['token']}"} for x in (a, b))
        http.post("/v1/heartbeat", headers=hb)
        http.post("/v1/sessions/wait", json={"harness": "claude-code", "session_id": "sb", "timeout": 0})
        pid_b = http.get("/v1/me", headers=hb).json()["id"]
        pid_a = http.get("/v1/me", headers=ha).json()["id"]
        http.post("/v1/dms", headers=ha, json={"recipient_id": pid_b, "body": "wake up", "delivery": "immediate"})
        http.post("/v1/sessions/wait", json={"harness": "claude-code", "session_id": "sb", "timeout": 0})
        gid = next(ch["id"] for ch in http.get("/ui/channels").json() if ch["name"] == "general")
        http.put(f"/ui/channels/{gid}/settings/send_immediate", json={"participant_ids": [pid_a]})

        log = http.get("/ui/log").json()["entries"]
        paths = [e["path"] for e in log]
        assert "/v1/heartbeat" not in paths  # routine: hidden by default
        assert any(e["path"] == "/v1/heartbeat" for e in http.get("/ui/log?polling=true").json()["entries"])
        shim = next(e for e in log if e["path"] == "/v1/shims")
        assert a["token"] not in shim["response"] and "[redacted]" in shim["response"]
        dm = next(e for e in log if e["path"] == "/v1/dms")
        assert dm["caller"] == pid_a and dm["status"] == 200 and "wake up" in dm["request"]
        wake = next(e for e in log if e["direction"] == "wake")
        assert wake["peer"] == pid_b and wake["caller"] == pid_a and "immediate message" in wake["response"]
        assert next(e for e in log if e["path"].startswith("/ui/channels/"))["caller"] == "thomas"
        assert all(not e["path"].startswith("/ui/log") for e in http.get("/ui/log").json()["entries"])
        newest = http.get("/ui/log").json()["newest"]
        assert http.get(f"/ui/log?after={newest}").json()["entries"] == []
        assert [e["direction"] for e in http.get("/ui/log?direction=wake").json()["entries"]] == ["wake"]


def test_relays_own_requests_are_logged():
    import anyio
    import httpx

    from relay.reqlog import LoggingTransport, RequestLog
    from relay.switchboard import SwitchboardClient

    store = Store(Database(":memory:"))
    log = RequestLog(store)
    mock = httpx.MockTransport(lambda req: httpx.Response(200, json=[{"id": "s1", "token": "sekrit"}]))

    async def main():
        sb = SwitchboardClient("http://127.0.0.1:7777", "host-token", transport=LoggingTransport(log, mock))
        assert (await sb.sessions())[0]["id"] == "s1"
        await sb.close()

    anyio.run(main)
    [entry] = log.entries(polling=True)["entries"]
    assert (entry["direction"], entry["method"], entry["path"], entry["status"]) == ("out", "GET", "/sessions", 200)
    assert "sekrit" not in entry["response"] and "host-token" not in str(entry)
    assert entry["polling"] == 1


def post_at(store, sender, body, t, monkeypatch):
    from relay import store as store_mod

    monkeypatch.setattr(store_mod, "_now", lambda: t)
    return store.post_to_channel(me(sender), "#general", body)["message"]["id"]


def test_context_is_at_most_n_posts_from_m_minutes_before_the_first_new_one(store, monkeypatch):
    import time as _time

    rec, other = agent(store, "c1"), agent(store, "c2")
    t0 = _time.time()
    ids = [post_at(store, other, f"old {i}", t0 + i * 60, monkeypatch) for i in range(30)]  # one a minute
    store.set_channel_setting("general", "receive_immediate", [rec])
    new = post_at(store, other, "the new one", t0 + 30 * 60, monkeypatch)
    [entry] = store.get_unread(me(rec))
    text = entry["transcript"]
    prev = text.split("Previous context:")[1].split("--- New messages ---")[0]
    shown = [i for i in ids if f"[{i} | " in prev]
    assert shown == ids[-10:]  # 30 in the last 30 minutes: only the last 10
    assert f"[{new} | " in text.split("--- New messages ---")[1]
    assert "[Relay #general | You: " in text and "| 1 new message]" in text

    store.set_channel_setting("general", "context_minutes", value=3)
    post_at(store, other, "second new", t0 + 31 * 60, monkeypatch)
    prev = store.get_unread(me(rec))[0]["transcript"].split("Previous context:")[1].split("---")[0]
    assert prev.count("[") == 3  # only the posts from the 3 minutes before it
    store.set_channel_setting("general", "context_messages", value=0)
    post_at(store, other, "third new", t0 + 32 * 60, monkeypatch)
    assert "Previous context:" not in store.get_unread(me(rec))[0]["transcript"]


def test_wakes_wait_while_the_agent_takes_a_turn_and_go_out_together(store):
    sender, rec = agent(store, "c1"), agent(store, "c2")
    store.set_channel_setting("general", "receive_immediate", [rec])
    store.turn_event("claude-code", "c2", "end")  # its harness reports turn ends
    store.inbox_notice("claude-code", "c2", turn=True)  # a prompt was submitted: busy
    store.post_to_channel(me(sender), "#general", "one")
    store.post_to_channel(me(sender), "#general", "two")
    assert store.wake_check("claude-code", "c2")["held"]
    store.turn_event("claude-code", "c2", "end")
    wake = store.wake_check("claude-code", "c2")["wake"]
    assert "one" in wake and "two" in wake and "| 2 new messages]" in wake
    # Handing out a wake starts the woken turn: the next post waits for its end.
    store.post_to_channel(me(sender), "#general", "three")
    assert store.wake_check("claude-code", "c2")["wake"] is None
    store.turn_event("claude-code", "c2", "end")
    wake = store.wake_check("claude-code", "c2")["wake"]
    assert "three" in wake.split("--- New messages ---")[1] and "one" not in wake.split("--- New messages ---")[1]


def test_a_harness_that_never_reports_turn_ends_is_not_held(store):
    sender, rec = agent(store, "c1"), agent(store, "c2")
    store.set_channel_setting("general", "receive_immediate", [rec])
    store.inbox_notice("claude-code", "c2", turn=True)
    store.post_to_channel(me(sender), "#general", "one")
    assert store.wake_check("claude-code", "c2")["wake"]


def test_a_stuck_turn_stops_holding(store, monkeypatch):
    from relay import store as store_mod

    sender, rec = agent(store, "c1"), agent(store, "c2")
    store.set_channel_setting("general", "receive_immediate", [rec])
    store.turn_event("claude-code", "c2", "end")
    store.inbox_notice("claude-code", "c2", turn=True)
    store.post_to_channel(me(sender), "#general", "one")
    later = store_mod._now() + store_mod.TURN_HOLD + 1
    monkeypatch.setattr(store_mod, "_now", lambda: later)
    store.session_heartbeat("claude-code", "c2")
    assert store.wake_check("claude-code", "c2")["wake"]


def test_history_before_a_message_id(store):
    a = agent(store, "c1")
    ids = [store.post_to_channel(me(a), "#general", f"m{i}")["message"]["id"] for i in range(6)]
    got = store.history(me(a), "#general", limit=2, before=ids[4])
    assert [m["id"] for m in got] == ids[2:4]
