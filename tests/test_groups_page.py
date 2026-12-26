"""The web page's list of agents beside a channel, and the groups' colors and order that sort it."""

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, NotFound, RelayError, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n):
    return store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]


def names(store):
    return [g["name"] for g in store.list_groups()]


def test_viewers_are_who_the_channel_lets_in(store):
    lead, added, other, gone = (agent(store, n) for n in range(4))
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    cid = store.create_channel("reports", created_by=HUMAN_ID)["id"]
    store.set_channel_override("reports", "role", "everyone", "channel.view", "deny", actor=HUMAN_ID)
    store.set_channel_override("reports", "role", "lead", "channel.view", "allow", actor=HUMAN_ID)
    store.set_channel_override("reports", "participant", added, "channel.view", "allow", actor=HUMAN_ID)
    general = next(c["id"] for c in store.list_conversations() if c["name"] == "general")
    seen = store.channel_viewers()
    assert set(seen[cid]) == {lead, added, HUMAN_ID}
    assert set(seen[general]) == {lead, added, other, gone, HUMAN_ID}
    store.set_participant_roles(lead, [], actor=HUMAN_ID)
    assert set(store.channel_viewers()[cid]) == {added, HUMAN_ID}


def test_new_groups_go_last_and_the_order_can_change(store):
    for n in ("zeta", "alpha", "mid"):
        store.save_group(n, actor=HUMAN_ID)
    assert names(store) == ["zeta", "alpha", "mid"]
    z, a, m = (g["id"] for g in store.list_groups())
    assert [g["id"] for g in store.order_groups([m, z], actor=HUMAN_ID)] == [m, z, a]  # one left out goes last
    store.save_group("newest", actor=HUMAN_ID)
    assert names(store) == ["mid", "zeta", "alpha", "newest"]
    with pytest.raises(NotFound):
        store.order_groups([999], actor=HUMAN_ID)
    assert names(store) == ["mid", "zeta", "alpha", "newest"]


def test_groups_from_before_the_order_stay_by_name(store):
    for n in ("b-team", "a-team"):
        store.save_group(n, actor=HUMAN_ID)
    with store.tx() as c:
        c.execute("UPDATE mention_groups SET position = 0")
    assert names(store) == ["a-team", "b-team"]


def test_color_is_kept_changed_and_cleared(store):
    a = agent(store, 1)
    assert store.save_group("ops", "Ops", [a], actor=HUMAN_ID)["color"] == ""
    assert store.save_group("ops", "Ops", [a], "#3498DB", actor=HUMAN_ID)["color"] == "#3498db"
    assert store.save_group("ops", "Other", [a], actor=HUMAN_ID)["color"] == "#3498db"
    for bad in ("red", "#fff", '#123456"><b>'):
        with pytest.raises(RelayError):
            store.save_group("ops", "Ops", [a], bad, actor=HUMAN_ID)
    assert store.save_group("ops", "Ops", [a], "", actor=HUMAN_ID)["color"] == ""


def test_the_page_gets_viewers_and_groups_in_order(store):
    a = agent(store, 1)
    http = TestClient(create_app(store, switchboard_url=None))
    one = http.put("/ui/groups/one", json={"members": [a], "color": "#e91e63"}).json()
    two = http.put("/ui/groups/two", json={"members": [a]}).json()
    assert [g["name"] for g in http.put("/ui/group-order", json={"ids": [two["id"], one["id"]]}).json()] == ["two", "one"]
    state = http.get("/ui/state").json()
    assert [(g["name"], g["color"]) for g in state["groups"]] == [("two", ""), ("one", "#e91e63")]
    assert [(r["name"], r["members"]) for r in state["mention_roles"]] == [("lead", [])]  # what @ offers and highlights
    general = next(c for c in state["conversations"] if c["name"] == "general")
    assert a in state["channel_viewers"][str(general["id"])]


def test_the_page_gets_each_agents_roles_in_order(store):
    a, b = agent(store, 1), agent(store, 2)
    for r in ("writer", "tester"):
        store.save_role(r, "", [], actor=HUMAN_ID)
    store.order_roles(["tester", "lead", "writer"], actor=HUMAN_ID)
    store.set_participant_roles(a, ["writer", "lead", "tester"], actor=HUMAN_ID)
    roles = TestClient(create_app(store, switchboard_url=None)).get("/ui/state").json()["roles"]
    assert roles[a] == ["tester", "lead", "writer"] and b not in roles  # "everyone" isn't named
