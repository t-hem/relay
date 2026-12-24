"""What agents see from the tools (agentview), asked for with X-Relay-Tool; the plain API is unchanged."""

from fastapi.testclient import TestClient

from relay import agentview
from relay.api import create_app
from relay.db import Database
from relay.store import Caller, Store


def world():
    store = Store(Database(":memory:"))
    ids = []
    for n in (1, 2):
        ids.append(store.session_start("codex", "box", f"s{n}", "startup", [n], cwd="/w")["participant_id"])
    token = store.register_shim("codex", "box", [1])["token"]
    client = TestClient(create_app(store, switchboard_url=None))
    client.headers["authorization"] = f"Bearer {token}"
    return store, client, ids


def test_only_clients_naming_the_tool_get_the_agent_view():
    store, client, (me, other) = world()
    store.send_dm(Caller(other), me, "first line\nsecond line")
    plain = client.get("/v1/me").json()
    assert plain["id"] == me
    text = client.get("/v1/me/unread", headers={"x-relay-tool": "get_unread_messages"})
    assert "first line\n    second line" in text.json() and f"send_dm to {other}" in text.json()
    assert '"binding":"bound"' in text.headers["x-relay-identity"]
    store.send_dm(Caller(other), me, "again")
    assert client.get("/v1/me/unread").json()[0]["body"] == "again"


def test_a_dm_result_says_whether_the_recipient_was_woken():
    store, client, (me, other) = world()
    r = client.post("/v1/dms", json={"recipient_id": other, "body": "hi"}, headers={"x-relay-tool": "send_dm"}).json()
    assert r["to"] == other and r["delivery"].startswith("The recipient was not woken.")
    assert agentview.delivery("immediate", None).startswith("Relay is waking the recipient")


def test_replies_in_a_channel_say_whose_message_they_answer():
    store, client, (me, other) = world()
    mine = store.post_to_channel(Caller(me), "general", "Restarting staging at 10:30.")["message"]["id"]
    theirs = store.post_to_channel(Caller(other), "general", "Please hold off.", reply_to=mine)["message"]["id"]
    store.post_to_channel(Caller(other), "general", "More on that.", reply_to=theirs)
    text = store.get_unread(Caller(me))[0]["transcript"]
    assert f"(replies to your message {mine}): Please hold off." in text
    assert f"(replies to message {theirs}): More on that." in text
