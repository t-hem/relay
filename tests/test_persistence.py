"""Handing a host's Keep active over to its Switchboard (persistence.py)."""

import pytest

from relay.db import Database
from relay.store import Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def kept(store, n, host="h"):
    pid = store.session_start("claude-code", host, f"conv{n}", "startup", [100 + n], cwd="/w")["participant_id"]
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_agent = 'claude', sb_cwd = '/w', sb_session_id = ? WHERE id = ?", (f"sb{n}", pid))
    store.set_keep_active(pid, True)
    return pid


def test_handover_stops_restoring_and_sends_the_list_once(store):
    a, b = kept(store, 1), kept(store, 2)
    # Before: an older Switchboard (no list) gets restores from Relay.
    assert store.switchboard_inventory("h", [])["restores"]
    out = store.switchboard_inventory("h", [], persistence=[])
    assert out["restores"] == []  # never both
    assert sorted(e["conversationId"] for e in out["persist_put"]) == ["conv1", "conv2"]
    # The list shows them: mirrored, nothing sent again.
    entries = [{"conversationId": "conv1", "state": "running", "sessionId": "sbX"},
               {"conversationId": "conv2", "state": "failed", "detail": "folder gone"}]
    out = store.switchboard_inventory("h", [], persistence=entries)
    assert out["persist_put"] == [] and out["restores"] == []
    ka = store.get_participant(a)["keep_active"]
    assert (ka["state"], ka["kept_by"]) == ("running", "Switchboard")
    kb = store.get_participant(b)["keep_active"]
    assert (kb["state"], kb["detail"]) == ("needs_attention", "folder gone")
    # A missing list later (unreadable) doesn't hand it back.
    assert store.switchboard_inventory("h", [])["restores"] == []


def test_toggles_after_handover_go_to_switchboard(store):
    a = kept(store, 1)
    store.switchboard_inventory("h", [], persistence=[{"conversationId": "conv1", "state": "running"}])
    store.set_keep_active(a, False)
    out = store.switchboard_inventory("h", [], persistence=[{"conversationId": "conv1", "state": "running"}])
    assert out["persist_delete"] == [{"participant_id": a, "conversationId": "conv1"}]
    out = store.switchboard_inventory("h", [], persistence=[])
    assert out["persist_delete"] == [] and store.get_participant(a)["keep_active"] is None
    store.set_keep_active(a, True)
    assert [e["conversationId"] for e in store.switchboard_inventory("h", [], persistence=[])["persist_put"]] == ["conv1"]


def test_a_followed_conversation_still_matches_and_removal_in_switchboard_is_followed(store):
    a = kept(store, 1)
    store.switchboard_inventory("h", [], persistence=[{"conversationId": "conv1", "state": "running"}])
    # The agent /cleared into conv1b; Switchboard followed it first.
    with store.tx() as c:
        c.execute("INSERT INTO harness_sessions (harness, session_id, participant_id, cwd, created_at) VALUES"
                  " ('claude-code', 'conv1b', ?, '/w', 9e9)", (a,))
    out = store.switchboard_inventory("h", [], persistence=[{"conversationId": "conv1b", "state": "running"}])
    assert out["persist_put"] == []
    assert store.get_participant(a)["keep_active"]["conversation_id"] == "conv1b"
    # Removed in Switchboard: Relay's toggle follows.
    store.switchboard_inventory("h", [], persistence=[])
    assert store.get_participant(a)["keep_active"] is None


def test_other_hosts_keep_relay_restores(store):
    kept(store, 1, host="h")
    kept(store, 2, host="far")
    store.switchboard_inventory("h", [], persistence=[])
    assert store.switchboard_inventory("far", [])["restores"]
