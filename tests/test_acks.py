import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, NotFound, RelayError, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    store.wake_check("claude-code", f"s{n}")
    return pid


def test_ack_shows_on_the_message_reads_it_and_wakes_nobody(store):
    a, b = agent(store, 1), agent(store, 2)
    msg = store.send_dm(Caller(a), b, "deployed the fix", delivery="immediate")["message"]
    store.ack_message(Caller(b), msg["id"], "thanks, verified")
    assert store.get_unread(Caller(b)) == []
    assert store.wake_check("claude-code", "s2")["wake"] is None  # its pending wake was dropped
    assert store.get_unread(Caller(a)) == [] and store.wake_check("claude-code", "s1")["wake"] is None  # no loop
    [seen] = store.history(Caller(a), b)[-1]["acks"]
    assert (seen["participant_id"], seen["note"]) == (b, "thanks, verified")


def test_acking_a_later_dm_leaves_earlier_unread_ones_unread(store):
    a, b = agent(store, 1), agent(store, 2)
    first = store.send_dm(Caller(a), b, "one")["message"]
    second = store.send_dm(Caller(a), b, "two")["message"]
    store.ack_message(Caller(b), second["id"])
    assert [m["body"] for m in store.get_unread(Caller(b))] == ["one", "two"]
    store.ack_message(Caller(b), first["id"])


def test_ack_needs_access_and_not_your_own(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    dm = store.send_dm(Caller(a), b, "private")["message"]
    with pytest.raises(NotFound):
        store.ack_message(Caller(c), dm["id"])
    with pytest.raises(RelayError):
        store.ack_message(Caller(a), dm["id"])
    post = store.post_to_channel(Caller(a), "#general", f"@{c} fyi")["message"]
    store.set_channel_override("general", "participant", c, "channel.view", "deny", actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.ack_message(Caller(c), post["id"])


def test_channel_read_cursor_follows_fetches_and_survives_a_rename(store):
    a, b = agent(store, 1), agent(store, 2)
    ch = store.create_channel("ops", created_by=HUMAN_ID)
    for i in range(3):
        store.post_to_channel(Caller(a), "#ops", f"post {i}")
    assert store.channel_unread_counts(b)[ch["id"]] == 3
    store.update_channel(ch["id"], name="operations", actor=HUMAN_ID)
    assert store.channel_unread_counts(b)[ch["id"]] == 3
    store.history(Caller(b), "#operations", limit=2, before=10**9)  # older page: cursor stays
    assert store.channel_unread_counts(b)[ch["id"]] == 3
    store.history(Caller(b), "#operations")
    assert store.channel_unread_counts(b)[ch["id"]] == 0
    store.post_to_channel(Caller(a), "#operations", f"@{b} one more")
    store.get_unread(Caller(b))  # the transcript counts as read
    assert store.channel_unread_counts(b)[ch["id"]] == 0 and store.channel_unread_counts(a)[ch["id"]] == 0


def test_route():
    with TestClient(create_app(Store(Database(":memory:")), switchboard_url=None)) as http:
        tokens = [http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [n]}).json()["token"]
                  for n in (100, 200)]
        for sid, anc in (("sa", [900, 100]), ("sb", [901, 200])):
            http.post("/v1/sessions/start", json={"harness": "claude-code", "host": "h", "session_id": sid, "ancestors": anc})
        ha, hb = ({"Authorization": f"Bearer {t}"} for t in tokens)
        b = http.get("/v1/me", headers=hb).json()["id"]
        mid = http.post("/v1/dms", headers=ha, json={"recipient_id": b, "body": "ping"}).json()["message"]["id"]
        r = http.post(f"/v1/messages/{mid}/ack", headers=hb, json={"note": "seen"})
        assert r.status_code == 200 and r.json()["acknowledged"] == mid
        assert http.post(f"/v1/messages/{mid}/ack", headers=ha, json={}).status_code == 400
