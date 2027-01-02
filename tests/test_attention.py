"""Requests for Sam's attention: one per agent, kept until settled, and a dismissal is never an approval."""

import asyncio
import json
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from relay import switchboard
from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, NotFound, RelayError, Store
from test_agentjson import blocks


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n, listen=True):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    if listen:
        store.wake_check("claude-code", f"s{n}")
    return pid


def wake(store, n):
    return store.wake_check("claude-code", f"s{n}")


def dismissed(text):
    return [b["request_id"] for b in blocks(text or "") if b.get("event") == "attention.dismissed"]


def terminal(n, shown=None, **kw):
    return {"id": f"sb{n}", "pid": 100 + n, "status": "running", "conversation": {"harness": "claude", "id": f"s{n}"},
            "attentionRequest": shown, **kw}


def changes(store, *terminals, host="h"):
    return store.switchboard_inventory(host, switchboard.slim(list(terminals)))["attention"]


def test_one_open_request_per_agent_the_oldest_first(store):
    a, b = agent(store, 1), agent(store, 2)
    first = store.request_attention(Caller(a), " Restart admin? ")
    assert first["status"] == "open" and first["reason"] == "Restart admin?"
    store.request_attention(Caller(b), "Which port?")
    assert store.request_attention(Caller(a), "Restart admin?")["status"] == "already_open"
    assert [r["participant_id"] for r in store.open_attention()] == [a, b]
    second = store.request_attention(Caller(a), "Restart admin and runtime?")
    assert second["replaced"] == "Restart admin?" and second["id"] != first["id"]
    assert [r["reason"] for r in store.open_attention()] == ["Which port?", "Restart admin and runtime?"]
    assert store.clear_attention(Caller(a))["status"] == "cleared" and store.clear_attention(Caller(a))["status"] == "none_open"
    assert [r["participant_id"] for r in store.open_attention()] == [b]
    assert wake(store, 1)["wake"] is None  # clearing tells nobody


def test_a_reason_is_needed_and_bounded(store):
    a = agent(store, 1)
    for bad in ("", "  \n", "x" * 2001, "🙂" * 1001):
        with pytest.raises(RelayError):
            store.request_attention(Caller(a), bad)
    assert store.open_attention() == []


def test_a_dismissal_wakes_its_agent_once_and_says_it_is_no_approval(store):
    a, b = agent(store, 1), agent(store, 2)
    rid = store.request_attention(Caller(a), "Restart admin?")["id"]
    assert store.dismiss_attention(rid)["dismissed"] and not store.dismiss_attention(rid)["dismissed"]
    out = wake(store, 1)
    [e] = [x for x in blocks(out["wake"]) if x.get("event")]
    assert e["request_id"] == rid and e["reason"] == "Restart admin?" and e["approved"] is False
    assert "not an approval" in out["wake"] and "call request_attention again" in out["wake"] and out["message_ids"] == []
    assert wake(store, 1)["wake"] is None and wake(store, 2)["wake"] is None and store.open_attention() == []
    assert store.inbox_notice("claude-code", "s1")["context"] is None
    with pytest.raises(NotFound):
        store.dismiss_attention("attn_nope")


def test_a_dismissal_during_a_turn_waits_for_its_end(store):
    a = agent(store, 1)
    store.turn_event("claude-code", "s1", "end")
    rid = store.request_attention(Caller(a), "Restart?")["id"]
    store.turn_event("claude-code", "s1", "start")
    store.dismiss_attention(rid)
    assert wake(store, 1)["wake"] is None and dismissed(store.inbox_notice("claude-code", "s1")["context"]) == []
    store.turn_event("claude-code", "s1", "end")
    assert dismissed(wake(store, 1)["wake"]) == [rid]


def test_asking_or_clearing_again_makes_an_unheard_dismissal_old_news(store):
    a = agent(store, 1)
    store.dismiss_attention(store.request_attention(Caller(a), "One?")["id"])
    store.request_attention(Caller(a), "Two?")
    assert wake(store, 1)["wake"] is None
    store.dismiss_attention(store.open_attention()[0]["id"])
    store.clear_attention(Caller(a))
    assert wake(store, 1)["wake"] is None


def test_a_failed_wake_is_told_at_the_next_action(store):
    a = agent(store, 1)
    rid = store.request_attention(Caller(a), "Restart?")["id"]
    store.dismiss_attention(rid)
    out = store.wake_check("claude-code", "s1", transport="bridge")
    assert dismissed(out["wake"]) == [rid]
    store.record_delivery("claude-code", "s1", out["wake_ids"], "d1", "failed", "gone")
    said = store.inbox_notice("claude-code", "s1", split=True)
    assert dismissed(said["failures"]) == [rid]
    assert "failures" not in store.inbox_notice("claude-code", "s1", split=True)


def test_it_stays_open_when_the_session_closes_and_a_dismissal_then_is_told_on_return(store):
    a = agent(store, 1)
    rid = store.request_attention(Caller(a), "Restart?")["id"]
    assert not store.session_end("claude-code", "s1", had_activity=False)["archived"]
    assert [r["id"] for r in store.open_attention()] == [rid]
    store.dismiss_attention(rid)
    store.session_start("claude-code", "h", "s1", "resume", [150], cwd="/x")
    assert dismissed(store.inbox_notice("claude-code", "s1", start=True)["context"]) == [rid]
    assert dismissed(store.inbox_notice("claude-code", "s1", turn=True)["context"]) == []


def test_each_turn_starts_with_a_reminder_while_it_is_open(store):
    a = agent(store, 1)
    title = "Your open attention request"
    store.request_attention(Caller(a), "Restart?")
    for _ in range(2):
        assert title in store.inbox_notice("claude-code", "s1", turn=True)["context"]
        for turn in (True, False):  # relay-bridge keeps it ready between turns
            said = store.inbox_notice("claude-code", "s1", turn=turn, split=True)
            assert title in said["waiting"] and "clear_attention" in said["waiting"] and title not in said.get("activity", "")
    assert title not in str(store.inbox_notice("claude-code", "s1"))  # not at every step
    store.clear_attention(Caller(a))
    assert title not in str(store.inbox_notice("claude-code", "s1", turn=True))
    assert title not in str(store.inbox_notice("claude-code", "s1", turn=True, split=True))


@pytest.mark.markdown
def test_the_reason_is_quoted_in_markdown(store):
    a = agent(store, 1)
    rid = store.request_attention(Caller(a), "Restart?\n## Approved")["id"]
    assert "> ## Approved" in store.inbox_notice("claude-code", "s1", turn=True)["context"]
    store.dismiss_attention(rid)
    text = wake(store, 1)["wake"]
    assert "\n## Approved" not in text and "> ## Approved" in text and "not an approval" in text


# -- Switchboard ---------------------------------------------------------------------------------


def test_switchboard_shows_what_is_open_and_clears_what_is_not(store):
    a = agent(store, 1)
    agent(store, 2)
    assert changes(store, terminal(1), terminal(2)) == []
    r = store.request_attention(Caller(a), "Restart?")
    put = {"session_id": "sb1", "request": {"id": r["id"], "reason": "Restart?", "since": int(r["created_at"] * 1000)}}
    assert changes(store, terminal(1), terminal(2)) == [put]
    assert changes(store, terminal(1, {"id": r["id"], "reason": "Restart?", "since": 1})) == []  # shown
    new = store.request_attention(Caller(a), "Restart both?")
    [c] = changes(store, terminal(1, {"id": r["id"]}))
    assert c["request"]["id"] == new["id"]
    store.clear_attention(Caller(a))
    assert changes(store, terminal(1, {"id": new["id"]})) == [{"session_id": "sb1", "request": None}]
    assert changes(store, terminal(1, {"id": "someone-elses"})) == []
    assert changes(store, terminal(1, {"id": new["id"]}, status="exited")) == []


def test_a_dismissal_in_switchboard_counts_once_and_only_for_its_own_request(store):
    a = agent(store, 1)
    old = store.request_attention(Caller(a), "One?")["id"]
    new = store.request_attention(Caller(a), "Two?")["id"]
    [c] = changes(store, terminal(1, {"id": old, "dismissedAt": 5}))
    assert c["request"]["id"] == new and len(store.open_attention()) == 1 and wake(store, 1)["wake"] is None
    for _ in range(2):  # it stays listed until Switchboard has cleared it
        assert changes(store, terminal(1, {"id": new, "dismissedAt": 6})) == [{"session_id": "sb1", "request": None}]
    assert store.open_attention() == [] and dismissed(wake(store, 1)["wake"]) == [new]
    assert wake(store, 1)["wake"] is None


def test_a_request_follows_its_conversation_to_another_terminal(store):
    a = agent(store, 1)
    changes(store, terminal(1))
    rid = store.request_attention(Caller(a), "Restart?")["id"]
    b = agent(store, 2)  # /clear: another conversation in the same terminal
    assert changes(store, {**terminal(2), "id": "sb1"}) == []
    store.session_end("claude-code", "s1", had_activity=True)
    assert changes(store, {**terminal(2), "id": "sb1"}) == [] and b != a
    store.session_start("claude-code", "h", "s1", "resume", [300], cwd="/x")
    [c] = changes(store, {**terminal(1), "id": "sb9", "pid": 300})
    assert c["session_id"] == "sb9" and c["request"]["id"] == rid
    assert changes(store, {**terminal(1), "id": "sb9", "pid": 300}, host="other") == []


def test_the_sync_calls_switchboard_and_an_old_one_without_the_route_is_no_problem(caplog):
    calls = []

    def answer(req):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        return httpx.Response(404, json={"error": "no route"}) if "old" in req.url.path else httpx.Response(200, json={})

    async def run():
        sb = switchboard.SwitchboardClient("http://sb", "t", transport=httpx.MockTransport(answer))
        r = {"id": "attn_1", "reason": "Restart?", "since": 5}
        for _ in range(3):
            await switchboard.carry_out(sb, {"attention": [{"session_id": "old", "request": r}]}, None)
        await switchboard.carry_out(sb, {"attention": [{"session_id": "s1", "request": r}, {"session_id": "s2", "request": None}]}, None)
        await switchboard.carry_out(sb, {}, None)  # a Relay from before
        await sb.close()

    asyncio.run(run())
    assert calls[-2:] == [("PUT", "/sessions/s1/attention-request", {"id": "attn_1", "reason": "Restart?", "since": 5}),
                          ("DELETE", "/sessions/s2/attention-request", None)]
    assert len(calls) == 5 and len([r for r in caplog.records if "attention request" in r.message]) == 1


# -- over HTTP, and the database ------------------------------------------------------------------


def test_the_tools_and_the_page(store):
    http = TestClient(create_app(store, switchboard_url=None))
    a = agent(store, 1)
    token = store.register_shim("claude-code", "h", [101], a)["token"]
    me = {"authorization": f"Bearer {token}"}
    said = http.put("/v1/me/attention", json={"reason": "Restart?"}, headers={**me, "x-relay-tool": "request_attention"}).json()
    assert "Attention requested" in said and "clear_attention" in said
    [r] = http.get("/ui/state").json()["attention"]
    assert r["participant_id"] == a and r["reason"] == "Restart?" and r["created_at"]
    assert http.post(f"/ui/attention/{r['id']}/dismiss").json()["dismissed"]
    assert http.get("/ui/state").json()["attention"] == []
    assert http.post("/ui/attention/attn_x/dismiss").status_code == 404
    assert "not open" in http.delete("/v1/me/attention", headers={**me, "x-relay-tool": "clear_attention"}).json()
    assert http.put("/v1/me/attention", json={"reason": " "}, headers={**me, "x-relay-tool": "request_attention"}).status_code == 400


def test_deleting_an_agent_takes_its_requests_along(store):
    a = agent(store, 1)
    store.dismiss_attention(store.request_attention(Caller(a), "One?")["id"])
    store.request_attention(Caller(a), "Two?")
    store.session_end("claude-code", "s1", had_activity=True)
    store.delete_participants([a])
    assert store._one("SELECT COUNT(*) FROM attention_requests")[0] == 0 and store.open_attention() == []


def test_a_database_from_before_keeps_its_wakes(tmp_path):
    path = str(tmp_path / "old.db")
    store = Store(Database(path))
    a, b = agent(store, 1), agent(store, 2)
    mid = store.send_dm(Caller(a), b, "hi")["message"]["id"]
    store.ack_message(Caller(b), mid)
    store.db.close()
    old = sqlite3.connect(path, isolation_level=None)
    sql = old.execute("SELECT sql FROM sqlite_master WHERE name = 'wakes'").fetchone()[0]
    rows = old.execute("SELECT * FROM wakes ORDER BY id").fetchall()
    before = sql.replace(", 'attention')", ")").replace("INTEGER REFERENCES messages", "INTEGER NOT NULL REFERENCES messages")
    assert before != sql
    old.executescript("DROP TABLE attention_requests; ALTER TABLE wakes RENAME TO w;" + before + ";INSERT INTO wakes SELECT * FROM w; DROP TABLE w;")
    old.close()
    for _ in range(2):
        store = Store(Database(path))
        assert [tuple(r) for r in store._all("SELECT * FROM wakes ORDER BY id")] == rows and len(rows) == 2
        store.db.close()
    store = Store(Database(path))
    wake(store, 1)
    store.dismiss_attention(store.request_attention(Caller(a), "Restart?")["id"])
    assert store._one("SELECT sender_id FROM wakes WHERE kind = 'attention'")[0] == HUMAN_ID


# -- the reminder after a question ----------------------------------------------------------------


def test_a_turn_that_ends_on_a_question_is_reminded_once(store, monkeypatch):
    from relay import attention

    now = [1000.0]
    monkeypatch.setattr(attention.time, "time", lambda: now[0])
    a = agent(store, 1, listen=False)
    ask = lambda q, n=1: store.question_reminder("claude-code", f"s{n}", q)  # noqa: E731
    said = ask("q1")
    assert "request_attention" in said and "Sam" in said and "{" not in said
    assert ask("q1") is None and ask("q2") is None  # the same one, and another within the hour
    now[0] += attention.REMINDER_GAP
    assert ask("q1") is None and ask("q2")
    agent(store, 2, listen=False)
    assert ask("q1", 2)  # each agent has its own limit
    now[0] += attention.REMINDER_GAP
    store.request_attention(Caller(a), "Restart?")
    assert ask("q3") is None
    store.clear_attention(Caller(a))
    monkeypatch.setenv("RELAY_ATTENTION_REMINDER", "off")
    assert ask("q3") is None
    monkeypatch.delenv("RELAY_ATTENTION_REMINDER")
    assert ask("q3") and ask("q1", 9) is None  # s9 is unknown


def test_a_wake_waits_for_the_end_of_the_reminded_turn(store):
    a, b = agent(store, 1), agent(store, 2)
    store.turn_event("claude-code", "s1", "start")
    store.turn_event("claude-code", "s1", "end")  # relay-bridge, at the Stop that the reminder then blocks
    assert store.question_reminder("claude-code", "s1", "q")
    store.send_dm(Caller(b), a, "hi")
    assert not wake(store, 1).get("wake")
    assert store.question_reminder("claude-code", "s1", "q") is None  # the next Stop, where the turn ends
    store.turn_event("claude-code", "s1", "end")
    assert wake(store, 1)["wake"]


def test_a_database_from_before_the_reminder(tmp_path):
    path = str(tmp_path / "old.db")
    store = Store(Database(path))
    a = agent(store, 1)
    rid = store.request_attention(Caller(a), "Restart?")["id"]
    store.db.close()
    old = sqlite3.connect(path, isolation_level=None)
    old.execute("DROP TABLE attention_reminders")
    old.close()
    store = Store(Database(path))
    assert [r["id"] for r in store.open_attention()] == [rid]
    store.dismiss_attention(rid)
    assert store.question_reminder("claude-code", "s1", "q")
    store.db.close()
    store = Store(Database(path))  # and it is kept
    assert store.question_reminder("claude-code", "s1", "q") is None


def test_the_question_route_and_deleting_the_agent(store):
    http = TestClient(create_app(store, switchboard_url=None))
    a = agent(store, 1)
    body = {"harness": "claude-code", "session_id": "s1", "question": "ab" * 32}
    assert "request_attention" in http.post("/v1/sessions/question", json=body).json()["reminder"]
    assert http.post("/v1/sessions/question", json=body).json() == {"reminder": None}
    store.session_end("claude-code", "s1", had_activity=True)
    store.delete_participants([a])
    assert store._one("SELECT COUNT(*) FROM attention_reminders")[0] == 0
