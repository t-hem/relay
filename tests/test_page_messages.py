"""What the web page gets to show replies, go back to a message and list pins."""

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import Caller, Store, HUMAN_ID


@pytest.fixture
def store():
    return Store(Database(":memory:"))


@pytest.fixture
def http(store):
    return TestClient(create_app(store, switchboard_url=None))


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    store.wake_check("claude-code", f"s{n}")
    return pid


def page(http, cid, **params):
    return http.get(f"/ui/conversations/{cid}/messages", params=params).json()


def test_three_alerts_answered_out_of_order_keep_their_parents(store, http):
    bot = agent(store, 1)
    alerts = [store.post_to_channel(Caller(bot), "#general", f"alert {i}")["message"] for i in range(3)]
    cid = alerts[0]["conversation_id"]
    order = [alerts[2]["id"], alerts[0]["id"], alerts[1]["id"]]
    for parent in order:
        r = http.post("/ui/channels/general/messages", json={"body": "looking", "reply_to": parent}).json()["message"]
        assert r["reply_to"] == parent and [m["participant_id"] for m in r["mentions"]] == [bot]
    shown = page(http, cid)
    assert [(m["parent"]["id"], m["parent"]["excerpt"], m["parent"]["sender_id"]) for m in shown[3:]] == [
        (order[0], "alert 2", bot), (order[1], "alert 0", bot), (order[2], "alert 1", bot)]
    assert shown[0]["replies"] == [{"id": shown[4]["id"], "sender_id": HUMAN_ID}] and shown[0]["parent"] is None
    text = store.wake_check("claude-code", "s1")["wake"]
    assert all(f'"reply_to":{p}' in text for p in order)


def test_a_reply_has_to_stay_in_its_conversation(store, http):
    a, b = agent(store, 1), agent(store, 2)
    post = store.post_to_channel(Caller(a), "#general", "hi")["message"]["id"]
    dm = store.send_dm(Caller(b), HUMAN_ID, "question")["message"]["id"]
    assert http.post("/ui/dms", json={"recipient_id": b, "body": "x", "reply_to": post}).status_code == 400
    assert http.post("/ui/channels/general/messages", json={"body": "x", "reply_to": dm}).status_code == 400
    assert http.post("/ui/dms", json={"recipient_id": b, "body": "answer", "reply_to": dm}).json()["message"]["reply_to"] == dm


def test_going_back_to_an_older_message_leaves_no_gap(store, http):
    a = agent(store, 1)
    ids = [store.post_to_channel(Caller(a), "#general", f"m{i}")["message"]["id"] for i in range(20)]
    with store.tx() as c:  # past the rate limit
        c.executemany("INSERT INTO messages (conversation_id, sender_id, body, requested_delivery, granted_delivery, created_at)"
                      " VALUES (1, ?, ?, 'normal', 'normal', 1)", [(a, f"n{i}") for i in range(400)])
        ids += [r["id"] for r in c.execute("SELECT id FROM messages WHERE id > ? ORDER BY id", (ids[-1],))]
    assert [m["id"] for m in page(http, 1)] == ids[-200:]
    assert [m["id"] for m in page(http, 1, start=ids[100])] == ids[60:]
    assert [m["id"] for m in page(http, 1, start=ids[3])] == ids
    [conv] = [c for c in http.get("/ui/state").json()["conversations"] if c["id"] == 1]
    assert conv["first_message_id"] == ids[0]


def test_a_deleted_original_is_said_to_be_gone(store, http):
    a, b = agent(store, 1), agent(store, 2)
    parent = store.post_to_channel(Caller(a), "#general", "soon gone")["message"]["id"]
    store.post_to_channel(Caller(b), "#general", "answer", parent)
    store.session_end("claude-code", "s1", had_activity=True)
    store.delete_participants([a])
    assert page(http, 1)[-1]["parent"] == {"id": parent, "missing": True}


def test_pins_are_listed_marked_and_seen_by_agents(store, http):
    a = agent(store, 1)
    one, two = (store.post_to_channel(Caller(a), "#general", t)["message"]["id"] for t in ("one", "two"))
    dm = store.send_dm(Caller(a), HUMAN_ID, "private")["message"]["id"]
    events = []
    store.subscribe(lambda kind, data: events.append(kind))
    for mid in (one, two):
        assert http.put(f"/ui/messages/{mid}/pin", json={"pinned": True}).json()["pinned"] is True
    assert events == ["channels", "channels"]  # every open page hears of it
    assert [m["id"] for m in http.get("/ui/conversations/1/pins").json()] == [two, one]
    assert [m["pinned"] for m in page(http, 1)] == [True, True] and f'"message_id":{one}' in store.context_packet(a)
    http.put(f"/ui/messages/{one}/pin", json={"pinned": False})
    assert [c["pin_count"] for c in http.get("/ui/state").json()["conversations"] if c["id"] == 1] == [1]
    assert http.put(f"/ui/messages/{dm}/pin", json={"pinned": True}).status_code == 400
