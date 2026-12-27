"""Acknowledgements: recorded once, told to the author alone, never lost and never announced twice."""


import re
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, NotFound, RelayError, Store
from test_agentjson import blocks


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    store.wake_check("claude-code", f"s{n}")
    return pid


def wake(store, n):
    return store.wake_check("claude-code", f"s{n}")["wake"]


def turn(store, n, state):
    store.turn_event("claude-code", f"s{n}", state)


def events(text):
    """The acknowledgements a wake or notice tells about, as (message, by whom)."""
    out = []
    for b in blocks(text or ""):
        out += b.get("events", [b] if b.get("event") else [])
    return [(e["message_id"], e["acknowledgement"]["agent_id"]) for e in out]


def dm(store, a, b, body="deployed the fix", **kw):
    return store.send_dm(Caller(a), b, body, **kw)["message"]["id"]


def test_an_ack_is_read_shown_on_the_message_and_wakes_the_author(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    mid = dm(store, a, b, "Did the fix work after restarting?")
    out = store.ack_message(Caller(b), mid)
    assert out["status"] == "acknowledged" and out["wake"]["status"] == "pending"
    assert store.get_unread(Caller(b)) == [] and wake(store, 2) is None  # read, so its own wake was dropped
    assert [x["participant_id"] for x in store.history(Caller(a), b)[-1]["acks"]] == [b]
    before = store._one("SELECT COUNT(*) FROM messages")[0]
    text = wake(store, 1)
    [e] = [x for x in blocks(text) if x.get("event")]
    assert e["event"] == "message.acknowledged" and e["message_id"] == mid and e["linked_reply_ids"] == []
    assert e["original_content"] == "Did the fix work after restarting?" and e["conversation"] == {"kind": "dm", "peer_id": b}
    assert "saw your message" in text and "If you still need a result" in text
    assert wake(store, 1) is None and wake(store, 3) is None  # told once; nobody else hears of it
    assert store.inbox_notice("claude-code", "s1")["context"] is None
    assert store.get_unread(Caller(a)) == [] and store._one("SELECT COUNT(*) FROM messages")[0] == before  # it is no message


def test_four_acks_while_the_author_works_make_two_wakes(store):
    author, *others = [agent(store, n) for n in range(1, 7)]
    turn(store, 1, "end")
    mid = store.post_to_channel(Caller(author), "#general", "Build 1.4 is out")["message"]["id"]
    acking, bystander = others[:4], others[4]
    store.ack_message(Caller(acking[0]), mid)
    assert events(wake(store, 1)) == [(mid, acking[0])]
    for pid in acking[1:]:  # the woken turn is running
        assert store.ack_message(Caller(pid), mid)["wake"]["status"] == "batched"
    assert wake(store, 1) is None
    assert store.inbox_notice("claude-code", "s1")["context"] is None  # not slipped into the turn either
    turn(store, 1, "end")
    assert events(wake(store, 1)) == [(mid, p) for p in acking[1:]]
    turn(store, 1, "end")
    assert wake(store, 1) is None
    assert all(wake(store, n) is None for n in range(2, 7)) and bystander
    assert len(store.history(Caller(bystander), "#general")[-1]["acks"]) == 4


def test_idle_between_acks_means_a_wake_for_each(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    mid = store.post_to_channel(Caller(a), "#general", "hi")["message"]["id"]
    for pid in (b, c):
        store.ack_message(Caller(pid), mid)
        assert events(wake(store, 1)) == [(mid, pid)]


def test_a_second_ack_changes_nothing(store):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    first = store.ack_message(Caller(b), mid)
    assert wake(store, 1)
    again = store.ack_message(Caller(b), mid)
    assert again["status"] == "already_acknowledged" and again["at"] == first["at"] and again["wake"] is None
    assert wake(store, 1) is None


def test_two_simultaneous_acks_make_one_receipt_and_one_wake(tmp_path):
    store = Store(Database(str(tmp_path / "r.db")))
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    gate, got = threading.Barrier(8), []

    def go():
        gate.wait()
        got.append(store.ack_message(Caller(b), mid)["status"])

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sorted(got) == ["acknowledged"] + ["already_acknowledged"] * 7
    assert store._one("SELECT COUNT(*) FROM wakes WHERE kind = 'ack'")[0] == 1


def test_a_note_is_refused_and_nothing_is_recorded(store):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    wake(store, 2)
    with pytest.raises(RelayError, match="send_dm.*post_to_channel"):
        store.ack_message(Caller(b), mid, "works, thanks")
    assert store.history(Caller(a), b)[-1]["acks"] == [] and wake(store, 1) is None
    assert store.ack_message(Caller(b), mid, "  ")["status"] == "acknowledged"  # an old client's empty note is fine


def test_ack_needs_access_and_not_your_own(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    mid = dm(store, a, b, "private")
    for who, error in ((c, NotFound), (a, RelayError)):
        with pytest.raises(error):
            store.ack_message(Caller(who), mid)
    with pytest.raises(NotFound):
        store.ack_message(Caller(c), 999)
    post = store.post_to_channel(Caller(a), "#general", "fyi")["message"]["id"]
    store.set_channel_override("general", "participant", c, "channel.view", "deny", actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.ack_message(Caller(c), post)
    assert store._one("SELECT COUNT(*) FROM message_acks")[0] == 0 and wake(store, 1) is None


def test_acking_a_later_dm_leaves_earlier_unread_ones_unread(store):
    a, b = agent(store, 1), agent(store, 2)
    first, second = dm(store, a, b, "one"), dm(store, a, b, "two")
    store.ack_message(Caller(b), second)
    assert [m["body"] for m in store.get_unread(Caller(b))] == ["one", "two"]
    store.ack_message(Caller(b), first)


def test_an_author_who_left_hears_when_they_return(store):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    store.session_end("claude-code", "s1", had_activity=True)
    out = store.ack_message(Caller(b), mid)
    assert out["wake"]["status"] == "not_requested" and "offline" in out["wake"]["error"]
    store.session_start("claude-code", "h", "s1", "resume", [101], cwd="/x")
    assert events(store.inbox_notice("claude-code", "s1", start=True)["context"]) == [(mid, b)]
    assert events(store.inbox_notice("claude-code", "s1")["context"]) == [] and wake(store, 1) is None


def test_a_pending_wake_lost_with_the_session_is_told_on_return(store):
    a, b = agent(store, 1), agent(store, 2)
    turn(store, 1, "end"); turn(store, 1, "start")
    mid = dm(store, a, b)
    store.ack_message(Caller(b), mid)
    store.session_end("claude-code", "s1", had_activity=True)
    store.session_start("claude-code", "h", "s1", "resume", [101], cwd="/x")
    # relay-bridge asks with split: it comes in the slot whose texts are never replaced
    assert events(store.inbox_notice("claude-code", "s1", start=True, split=True)["failures"]) == [(mid, b)]


def test_past_the_wake_limit_it_waits_for_the_next_action(store):
    a, b = agent(store, 1), agent(store, 2)
    store.set_wake_limit("wakes_per_pair", 1)
    first, second = dm(store, a, b, "one"), dm(store, a, b, "two")
    store.ack_message(Caller(b), first)
    assert events(wake(store, 1)) == [(first, b)]
    assert "limit" in store.ack_message(Caller(b), second)["wake"]["error"]
    assert wake(store, 1) is None
    assert events(store.inbox_notice("claude-code", "s1")["context"]) == [(second, b)]


@pytest.mark.parametrize("state,told_again", [("failed", True), ("uncertain", False), ("delivered", False)])
def test_only_a_failed_delivery_is_told_again(store, state, told_again):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    store.ack_message(Caller(b), mid)
    out = store.wake_check("claude-code", "s1", transport="bridge")
    store.record_delivery("claude-code", "s1", out["wake_ids"], "d1", state, "the session ended" if state == "failed" else "")
    assert events(store.inbox_notice("claude-code", "s1")["context"]) == ([(mid, b)] if told_again else [])
    assert store.inbox_notice("claude-code", "s2")["context"] is None or "Wake not delivered" not in store.inbox_notice("claude-code", "s2")["context"]


def test_an_answer_and_an_ack_go_out_together(store):
    a, b = agent(store, 1), agent(store, 2)
    turn(store, 1, "end"); turn(store, 1, "start")
    mid = dm(store, a, b, "Did it work?")
    store.ack_message(Caller(b), mid)
    reply = dm(store, b, a, "Yes, all green.", reply_to=mid)
    turn(store, 1, "end")
    text = wake(store, 1)
    [e] = [x for x in blocks(text) if x.get("event")]
    assert e["linked_reply_ids"] == [reply] and text.index("## New direct message") < text.index("## Message acknowledged")
    turn(store, 1, "end")
    assert wake(store, 1) is None and store.get_unread(Caller(a))[0]["body"] == "Yes, all green."


def test_an_author_who_lost_access_gets_no_content(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    mid = store.post_to_channel(Caller(a), "#general", "the old plan")["message"]["id"]
    store.ack_message(Caller(b), mid)
    store.set_channel_override("general", "participant", a, "channel.view", "deny", actor=HUMAN_ID)
    assert wake(store, 1) is None and store.inbox_notice("claude-code", "s1")["context"] is None
    assert store.ack_message(Caller(c), mid)["wake"] is None


def test_an_old_message_wakes_its_author_too(store):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    with store.tx() as c:
        c.execute("UPDATE messages SET created_at = created_at - 90000")
    store.ack_message(Caller(b), mid)
    assert events(wake(store, 1)) == [(mid, b)]


def test_acking_thomas_wakes_nobody(store):
    b = agent(store, 2)
    mid = dm(store, HUMAN_ID, b, "how is it going?")
    assert store.ack_message(Caller(b), mid)["wake"] is None and wake(store, 2) is None


def test_the_markdown_format_tells_the_author_too(monkeypatch):
    store = Store(Database(":memory:")); store.text_format = "markdown"
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b, "Did it work?")
    store.ack_message(Caller(b), mid)
    text = wake(store, 1)
    assert "## Message acknowledged" in text and "> Did it work?" in text and re.search(rf"SYSTEM\] Acknowledged by .*{b}", text)


def test_route(store):
    a, b = agent(store, 1), agent(store, 2)
    client = TestClient(create_app(store, switchboard_url=None))
    mid = dm(store, a, b)
    client.headers["authorization"] = f"Bearer {store.register_shim('claude-code', 'h', [102], b)['token']}"
    assert client.post(f"/v1/messages/{mid}/ack", json={"note": "ok"}).status_code == 400
    text = client.post(f"/v1/messages/{mid}/ack", json={}, headers={"x-relay-tool": "ack_message"}).json()
    done = next(x for x in blocks(text) if "status" in x)
    assert done["status"] == "acknowledged" and done["author"]["agent_id"] == a and done["wake"]["state"] == "pending"
    assert client.post(f"/v1/messages/{mid}/ack", json={}).json()["status"] == "already_acknowledged"
    assert client.put("/ui/settings/timezone", json={"text": "Europe/Berlin"}).json() == {"timezone": "Europe/Berlin"}
    assert client.get("/ui/state").json()["timezone"] == "Europe/Berlin"
    assert client.put("/ui/settings/timezone", json={"text": "nowhere"}).status_code == 400


def test_an_agent_with_acks_can_be_deleted(store):
    a, b = agent(store, 1), agent(store, 2)
    store.ack_message(Caller(b), store.post_to_channel(Caller(a), "#general", "hi")["message"]["id"])
    store.session_end("claude-code", "s2", had_activity=True)
    store.delete_participants([b])
    assert store._one("SELECT COUNT(*) FROM message_acks")[0] == 0


def test_an_existing_database_keeps_its_wakes_and_does_not_announce_old_acks(tmp_path):
    path = str(tmp_path / "old.db")
    store = Store(Database(path))
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    store.db.close()
    old = sqlite3.connect(path, isolation_level=None)  # as it was before this change
    old.execute("INSERT INTO message_acks (message_id, participant_id, note, at) VALUES (?, ?, 'on it', 5)", (mid, b))
    old.execute("ALTER TABLE message_acks DROP COLUMN told_at")
    sql = old.execute("SELECT sql FROM sqlite_master WHERE name = 'wakes'").fetchone()[0]
    rows = old.execute("SELECT * FROM wakes").fetchall()
    old.executescript("ALTER TABLE wakes RENAME TO w;" + sql.replace(", 'ack', 'attention')", ")").replace("INTEGER REFERENCES messages", "INTEGER NOT NULL REFERENCES messages") + ";INSERT INTO wakes SELECT * FROM w; DROP TABLE w;")
    old.close()
    for _ in range(2):  # and a second start changes nothing more
        store = Store(Database(path))
        assert [tuple(r) for r in store._all("SELECT * FROM wakes")] == rows and len(rows) == 1
        assert store._one("SELECT told_at FROM message_acks")[0] == 5
        assert store._one("SELECT 1 FROM sqlite_master WHERE name = 'wakes_pending'")
        store.db.close()
    store = Store(Database(path))
    second = dm(store, a, b, "two")
    store.ack_message(Caller(b), second)
    assert store.history(Caller(a), b)[0]["acks"][0]["note"] == "on it"

