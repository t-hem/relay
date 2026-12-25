"""Acknowledgement statuses: one per participant and message, changeable, with their history."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from relay.acks import STATUSES
from relay.api import create_app
from relay.db import Database
from relay.store import Caller, NotFound, RelayError, Store
from test_acks import agent, dm, events, turn, wake
from test_agentjson import blocks


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def acks(store, viewer, mid):
    return {a["participant_id"]: (a["status"], [h["status"] for h in a["history"]]) for a in store.get_message(viewer, mid)["acks"]}


def test_a_status_changes_and_its_author_is_told_each_time(store):
    a, b, c = (agent(store, n) for n in (1, 2, 3))
    mid = store.post_to_channel(Caller(a), "#general", "Reader stopped")["message"]["id"]
    steps = ["investigating", "confirmed", "in_progress", "resolved"]
    for before, status in zip([None, *steps], steps):
        out = store.ack_message(Caller(b), mid, status=status)
        assert (out["status"], out["ack_status"], out["previous_status"]) == ("acknowledged", status, before)
        text = wake(store, 1)
        assert events(text) == [(mid, b)] and f'"status":"{status}"' in text and "set the status shown above" in text
        assert store.ack_message(Caller(b), mid, status=status)["status"] == "already_acknowledged" and wake(store, 1) is None
    store.ack_message(Caller(c), mid)
    assert events(wake(store, 1)) == [(mid, c)]
    assert acks(store, a, mid) == {b: ("resolved", steps), c: ("ack", ["ack"])}
    store.ack_message(Caller(b), mid, status="false_positive")  # a correction
    assert acks(store, a, mid)[b][0] == "false_positive" and store._one("SELECT COUNT(*) FROM messages")[0] == 1


def test_changes_before_the_author_hears_come_as_one_with_the_latest(store):
    a, b = agent(store, 1), agent(store, 2)
    turn(store, 1, "end"); turn(store, 1, "start")
    mid = dm(store, a, b)
    for status in ("investigating", "resolved"):
        store.ack_message(Caller(b), mid, status=status)
    turn(store, 1, "end")
    text = wake(store, 1)
    assert events(text) == [(mid, b)] and '"status":"resolved"' in text and "investigating" not in text
    turn(store, 1, "end")
    assert wake(store, 1) is None


def test_a_late_retry_changes_nothing(store):
    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    store.ack_message(Caller(b), mid, status="investigating", request_id="r1")
    store.ack_message(Caller(b), mid, status="resolved", request_id="r2")
    out = store.ack_message(Caller(b), mid, status="investigating", request_id="r1")
    assert (out["status"], out["ack_status"]) == ("already_acknowledged", "resolved")
    assert acks(store, a, mid)[b] == ("resolved", ["investigating", "resolved"])


def test_refusals(store):
    a, b, c = (agent(store, n) for n in (1, 2, 3))
    mid = dm(store, a, b)
    with pytest.raises(RelayError, match="false_positive"):
        store.ack_message(Caller(b), mid, status="maybe")
    with pytest.raises(RelayError, match="can't carry a note"):
        store.ack_message(Caller(b), mid, "because", status="blocked")
    with pytest.raises(NotFound):
        store.ack_message(Caller(c), mid, status="resolved")
    assert store._one("SELECT COUNT(*) FROM ack_history")[0] == 0
    assert list(STATUSES) == ["ack", "lgtm", "approved", "blocked", "investigating", "in_progress", "confirmed", "false_positive",
                              "expected", "duplicate", "resolved"]


def test_a_program_gets_the_status_of_each_of_its_messages(store):
    a, b, c = (agent(store, n) for n in (1, 2, 3))
    alerts = [store.post_to_channel(Caller(a), "#general", f"alert {i}")["message"]["id"] for i in range(3)]
    for mid, who, status in ((alerts[2], b, "false_positive"), (alerts[0], c, "resolved"), (alerts[1], b, "investigating")):
        store.ack_message(Caller(who), mid, status=status)
    facts = {m["message_id"]: [(x["participant_id"], x["status"]) for x in m["acknowledgements"]] for m in store.message_facts(alerts)}
    assert facts == {alerts[0]: [(c, "resolved")], alerts[1]: [(b, "investigating")], alerts[2]: [(b, "false_positive")]}


def test_the_route_the_old_call_and_an_old_database(tmp_path):
    path = str(tmp_path / "r.db")
    store = Store(Database(path))
    a, b = agent(store, 1), agent(store, 2)
    first, second = dm(store, a, b), dm(store, a, b)
    http = TestClient(create_app(store, switchboard_url=None))
    head = {"Authorization": f"Bearer {store._one('SELECT token FROM shims WHERE participant_id = ?', (b,))['token']}"}
    assert http.post(f"/v1/messages/{first}/ack", json={}, headers=head).json()["ack_status"] == "ack"
    r = http.post(f"/v1/messages/{second}/ack", json={"status": "expected"}, headers={**head, "X-Relay-Tool": "ack_message", "X-Relay-Structured": "1"})
    assert blocks(r.json())[-1]["ack_status"] == "expected" and '"changed": true' in r.headers["x-relay-result"]
    store.db.close()
    old = sqlite3.connect(path)  # as it was before statuses
    old.executescript("DROP TABLE ack_history; ALTER TABLE message_acks DROP COLUMN status; UPDATE message_acks SET note = 'thanks'")
    old.close()
    for _ in range(2):  # opening it again adds nothing
        store = Store(Database(path))
        assert acks(store, a, second)[b] == ("ack", ["ack"]) and store.get_message(a, first)["acks"][0]["note"] == "thanks"
        assert store._one("SELECT COUNT(*) FROM ack_history")[0] == 2
        store.db.close()


@pytest.mark.markdown
def test_markdown(store):
    from relay import agentview

    a, b = agent(store, 1), agent(store, 2)
    mid = dm(store, a, b)
    out = store.ack_message(Caller(b), mid, status="investigating")
    assert "Status: investigating" in agentview.view(store, b)._ack_message(out)
    assert f"Status investigating from {b}" in wake(store, 1)
    store.ack_message(Caller(b), mid, status="resolved")
    said = agentview.view(store, a)._get_message(store.get_message(a, mid))
    assert f"Status resolved from {b}" in said and "### Earlier statuses" in said and "investigating at" in said
