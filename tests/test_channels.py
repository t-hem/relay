import json

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import NotFound, RelayError, Store

from test_settings import agent, me, reached


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def test_create_rename_topic_and_names(store):
    ch = store.create_channel("#Atlas", "Search routing")
    assert (ch["name"], ch["topic"], ch["archived"], ch["default"]) == ("atlas", "Search routing", False, False)
    assert [c["name"] for c in store.list_channels()] == ["general", "atlas"]
    renamed = store.update_channel(ch["id"], name="atlas-dev", topic="  routing   and ranking ")
    assert (renamed["id"], renamed["name"], renamed["topic"]) == (ch["id"], "atlas-dev", "routing and ranking")
    assert store.get_channel("#atlas-dev")["id"] == ch["id"] == store.get_channel(str(ch["id"]))["id"]
    for bad in ("", "-x", "has space", "x" * 33, "Ünïcode"):
        with pytest.raises(RelayError):
            store.create_channel(bad)
    with pytest.raises(RelayError):
        store.create_channel("atlas-dev")
    with pytest.raises(RelayError):
        store.update_channel("general", name="main")
    with pytest.raises(RelayError):
        store.update_channel("general", archived=True)
    with pytest.raises(NotFound):
        store.get_channel("nope")


def test_rename_keeps_history_and_unread(store):
    a, b = agent(store, "a"), agent(store, "b")
    ch = store.create_channel("ops")
    store.post_to_channel(me(a), "ops", f"@{b} the deploy is done")
    store.update_channel(ch["id"], name="operations")
    unread = store.get_unread(me(b))
    assert unread and "operations" in json.dumps(unread) and "the deploy is done" in json.dumps(unread)
    assert [m["body"] for m in store.history(me(a), "#operations")][-1] == f"@{b} the deploy is done"


def test_archived_channel_keeps_history_and_takes_no_posts(store):
    a = agent(store, "a")
    store.create_channel("old")
    store.post_to_channel(me(a), "old", "last word")
    store.update_channel("old", archived=True)
    with pytest.raises(RelayError, match="archived"):
        store.post_to_channel(me(a), "#old", "more")
    assert [m["body"] for m in store.history(me(a), "#old")] == ["last word"]
    assert [c["name"] for c in store.list_channels(include_archived=False)] == ["general"]
    store.update_channel("old", archived=False)
    store.post_to_channel(me(a), "old", "back")


def test_each_channel_has_its_own_always_receive_list(store):
    sender, rec = agent(store, "s"), agent(store, "r")
    store.create_channel("atlas")
    store.set_channel_setting("atlas", "receive_immediate", [rec])
    in_atlas = store.post_to_channel(me(sender), "atlas", "route planner is green")["message"]["id"]
    in_general = store.post_to_channel(me(sender), "general", "lunch?")["message"]["id"]
    assert reached(store, in_atlas) == {rec: ("always_receive", "immediate")}
    assert reached(store, in_general) == {}


def test_old_general_settings_move_into_general_once():
    db = Database(":memory:")
    Store(db)
    with db.lock:
        db.conn.execute("INSERT INTO settings (key, value) VALUES ('general_context_messages', '4')")
        db.conn.execute("INSERT INTO settings (key, value) VALUES ('general_send_immediate', '[\"sam\"]')")
    store = Store(db)  # a restart runs the move
    assert store.get_channel("general")["settings"]["context_messages"] == 4
    assert store.get_channel("general")["settings"]["send_immediate"] == ["sam"]
    with db.lock:
        assert db.conn.execute("SELECT COUNT(*) FROM settings WHERE key LIKE 'general_%'").fetchone()[0] == 0
    store.set_channel_setting("general", "context_messages", value=7)
    assert Store(db).get_channel("general")["settings"]["context_messages"] == 7


def test_channel_routes():
    app = create_app(Store(Database(":memory:")), sweep_interval=0, switchboard_url=None)
    with TestClient(app) as http:
        made = http.post("/ui/channels", json={"name": "atlas", "topic": "t"}).json()
        assert made["created_by"] == "sam"
        assert http.patch(f"/ui/channels/{made['id']}", json={"archived": True}).json()["archived"] is True
        assert http.put(f"/ui/channels/{made['id']}/settings/context_minutes", json={"value": 5}).json()["settings"][
            "context_minutes"] == 5
        assert http.post("/ui/channels", json={"name": "atlas"}).status_code == 400
        assert [c["name"] for c in http.get("/ui/channels").json()] == ["general", "atlas"]
