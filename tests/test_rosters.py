"""Rosters of three: hiring on demand, reusing after that, and launches whose outcome isn't known."""

import threading
import time

import httpx
import pytest

from relay import switchboard
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, RelayError, Store
from test_teams import HOST, agent, lead_of


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def running(*ids, **keys):
    return [{"id": i, "status": "running"} for i in ids] + [{"id": i, "status": "running", "idempotencyKey": k} for i, k in keys.items()]


def join(store, launch, n):
    """The host starts it, and its session joins Relay."""
    store.team_requests(HOST, [])
    store.launch_result(launch["launch_id"], True, f"sb{n}")
    pid = agent(store, n, f"sb{n}")
    store.team_requests(HOST, running(f"sb{n}"))
    return pid


def offline(store, pid):
    with store.tx() as c:
        c.execute("UPDATE participants SET last_seen = 0 WHERE id = ?", (pid,))


def ago(store, seconds):
    """Everything given out so far was given out this much earlier."""
    with store.tx() as c:
        c.execute("UPDATE team_launches SET updated_at = updated_at - ?, created_at = created_at - ?", (seconds, seconds))


def test_one_stopped_teammate_two_hires_then_reuse(store):
    lead = lead_of(store)
    old = agent(store, 2, "sb-old")
    store.add_teammate(lead, old)
    offline(store, old)
    first = store.start_teammate(lead, "auto", "a", brief="Task A")
    second = store.start_teammate(lead, "auto", "b", brief="Task B")
    assert [x["hired"] for x in (first, second)] == [True, True] and first["launch_id"] != second["launch_id"]
    assert store.roster_of(lead)["used"] == 3
    third = store.start_teammate(lead, "auto", "c", brief="Task C")
    assert (third["member_id"], third["hired"], third["state"]) == (old, False, "pending")
    hired = [join(store, first, 5), join(store, second, 6)]
    assert len({old, *hired}) == 3 and store.roster_of(lead)["used"] == 3
    fourth = store.start_teammate(lead, "auto", "d", brief="Task D")
    assert fourth["state"] == "no_candidate" and fourth["launch_id"] is None  # everyone was just given work
    ago(store, 700)
    fifth = store.start_teammate(lead, "auto", "e", brief="Task E")
    assert fifth["member_id"] in hired and store.get_unread(Caller(fifth["member_id"]))[-1]["body"] == "Task E"
    with pytest.raises(RelayError, match="roster is full"):
        store.start_teammate(lead, "new", "f")
    with pytest.raises(RelayError, match="roster is full"):
        store.add_teammate(lead, agent(store, 9))
    assert store.start_teammate(lead, "auto", "a")["launch_id"] == first["launch_id"]  # a retry, though it is full now


def test_four_requests_at_once_fill_three_places(tmp_path):
    store = Store(Database(str(tmp_path / "r.db")))
    lead, gate, got = lead_of(store), threading.Barrier(4), []

    def go(i):
        gate.wait()
        got.append(store.start_teammate(lead, "auto", f"k{i}")["state"])

    threads = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert sorted(got) == ["no_candidate", "pending", "pending", "pending"]


def test_two_automatic_requests_dont_land_on_one_idle_agent(store):
    lead = lead_of(store)
    mates = [agent(store, n, f"sb{n}") for n in (2, 3, 4)]
    for m in mates:
        store.add_teammate(lead, m)
    store.create_task(mates[0], "busy")
    store.turn_event("claude-code", "s3", "end"); store.turn_event("claude-code", "s3", "start")  # at work without a task
    first = store.start_teammate(lead, "auto", "a", brief="x")
    assert (first["member_id"], first["state"]) == (mates[2], "started")
    assert store.start_teammate(lead, "auto", "b", brief="y")["state"] == "no_candidate"
    task = store.create_task(mates[2], "x")
    store.finish_task(mates[2], task["ref"])
    assert store.start_teammate(lead, "random", "c", brief="z")["member_id"] == mates[2]


def test_retiring_frees_a_place_and_a_bigger_roster_only_stops_growing(store):
    lead = lead_of(store)
    mates = [agent(store, n, f"sb{n}") for n in (2, 3, 4)]
    for m in mates:
        store.add_teammate(lead, m)
    store.retire_teammate(mates[0], actor=lead)
    assert store.roster_of(lead)["used"] == 2 and store.start_teammate(lead, "auto", "a")["hired"]
    assert [m["availability"] for m in store.list_teammates(lead)][0] == "retired"
    store.set_team_size(2)
    assert store.roster_of(lead)["used"] == 3 and store.add_teammate(lead, mates[1])["member_id"] == mates[1]
    for bad in (0, 21, True, "3"):
        with pytest.raises(RelayError):
            store.set_team_size(bad)


def launched(store, launch):
    with store.tx() as c:
        r = c.execute("SELECT host, agent, cwd FROM team_launches WHERE id = ?", (launch["launch_id"],)).fetchone()
    return tuple(r)


def test_every_lead_can_hire_every_harness_in_its_own_folder(store):
    lead = lead_of(store)
    store.set_team_size(10)
    assert store.roster_of(lead)["hire"] == {"host": HOST, "folder": "/work", "harnesses": ["claude", "claude 2", "codex", "pi", "vibe"], "default": "claude"}
    named = {"claude-1": "claude", "claude-code": "claude", "Claude-2": "claude 2", "claude 2": "claude 2", "codex": "codex", "pi": "pi", "vibe": "vibe"}
    for said, agent_name in named.items():
        assert launched(store, store.start_teammate(lead, "new", said, harness=said)) == (HOST, agent_name, "/work")
    with pytest.raises(RelayError, match="choose from: claude, claude 2, codex, pi, vibe"):
        store.start_teammate(lead, "new", "x", harness="relay-pi")
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_agent = 'claude 2' WHERE id = ?", (lead,))
    assert launched(store, store.start_teammate(lead, "auto", "own"))[1] == "claude 2"  # the same as its own


def test_the_list_of_harnesses_can_change(store):
    lead = lead_of(store)
    assert store.set_team_harnesses(["codex", "newone", "Codex", " "]) == ["Codex", "newone"]
    assert store.start_teammate(lead, "auto", "a")["harness"] == "Codex"  # the lead's own isn't offered
    assert store.start_teammate(lead, "auto", "b", harness="newone")["harness"] == "newone"
    for bad in ([], [""], None):
        with pytest.raises(RelayError):
            store.set_team_harnesses(bad)


def test_the_folder_can_be_set_and_an_unknown_one_stops_a_hire(store):
    lead = lead_of(store)
    assert store.set_team_folder(lead, "/elsewhere")["own_folder"] == "/work"
    assert launched(store, store.start_teammate(lead, "auto", "a"))[2] == "/elsewhere"
    with pytest.raises(RelayError, match="full path"):
        store.set_team_folder(lead, "elsewhere")
    assert store.set_team_folder(lead, "")["folder"] == "/work"
    with store.tx() as c:  # outside Switchboard: the session's own folder
        c.execute("UPDATE participants SET sb_cwd = NULL, sb_agent = NULL WHERE id = ?", (lead,))
    assert launched(store, store.start_teammate(lead, "auto", "b")) == (HOST, "claude", "/x")
    with store.tx() as c:
        c.execute("UPDATE harness_sessions SET cwd = '' WHERE participant_id = ?", (lead,))
        c.execute("DELETE FROM team_launches")
    with pytest.raises(RelayError, match="ask Thomas|Ask Thomas"):
        store.start_teammate(lead, "auto", "c")
    mate = agent(store, 7, "sb-m")
    store.add_teammate(lead, mate)
    assert store.start_teammate(lead, "auto", "d")["member_id"] == mate


def test_a_teammate_cannot_hire_and_an_empty_roster_has_no_random_choice(store):
    lead = lead_of(store)
    assert store.start_teammate(lead, "random", "a")["state"] == "no_candidate"
    mate = agent(store, 2, "sb2")
    store.add_teammate(lead, mate)
    store.set_participant_roles(mate, ["lead"], actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.start_teammate(mate, "auto", "b")
    assert store.roster_of(mate)["limit"] is None and store.roster_of(mate)["hire"] is None


def test_a_named_teammate_that_is_starting_isnt_started_twice(store):
    lead = lead_of(store)
    mate = agent(store, 2, "sb2")
    store.add_teammate(lead, mate)
    offline(store, mate)
    store.start_teammate(lead, "existing", "a", member_id=mate)
    with pytest.raises(RelayError, match="starting"):
        store.start_teammate(lead, "existing", "b", member_id=mate)
    assert len(store.team_requests(HOST, [])["launches"]) == 1


def test_a_confirmed_failure_frees_the_place_and_an_unknown_one_waits_for_the_host(store):
    lead = lead_of(store)
    a, b = (store.start_teammate(lead, "auto", k, brief="once") for k in "ab")
    store.team_requests(HOST, [])
    store.launch_result(a["launch_id"], False, error="unknown agent")
    store.launch_result(b["launch_id"], False, error="no answer", uncertain=True)
    assert store.roster_of(lead)["used"] == 1
    # The answer was lost, but the host shows a session with that launch's key: same teammate, one brief.
    pid = agent(store, 5, "sbb")
    for _ in range(3):
        assert store.team_requests(HOST, running(sbb=b["launch_id"]))["launches"] == []
    assert store.get_launch_status(lead, "b")["member_id"] == pid and store.roster_of(lead)["used"] == 1
    ago(store, 100)
    for _ in range(3):
        store.team_requests(HOST, running(sbb=b["launch_id"]))
    assert [m["body"] for m in store.get_unread(Caller(pid))] == ["once"]


def test_a_relay_restart_during_a_launch(tmp_path):
    path = str(tmp_path / "r.db")
    store = Store(Database(path))
    lead = lead_of(store)
    launch = store.start_teammate(lead, "auto", "a")
    store.team_requests(HOST, [])
    store.db.close()
    store = Store(Database(path))  # the host's answer never arrived
    pid = agent(store, 5, "sb5")
    assert store.team_requests(HOST, running(sb5=launch["launch_id"]))["launches"] == []
    assert store.get_launch_status(lead, "a")["member_id"] == pid


def test_launches_that_never_settle(store):
    lead = lead_of(store)
    lost, stuck, waiting = (store.start_teammate(lead, "auto", k) for k in "abc")
    with store.tx() as c:
        c.execute("UPDATE team_launches SET host = 'off' WHERE id = ?", (waiting["launch_id"],))
    store.team_requests(HOST, [])
    store.launch_result(stuck["launch_id"], True, "sb-stuck")
    ago(store, 400)
    store.team_requests(HOST, running("sb-stuck"))
    state = lambda x: store.get_launch_status(lead, x["launch_id"])["state"]  # noqa: E731
    assert [state(x) for x in (lost, stuck, waiting)] == ["failed", "launching", "pending"]
    assert "waiting for an answer" in store.get_launch_status(lead, "b")["detail"] and store.roster_of(lead)["used"] == 2
    store.team_requests(HOST, [])  # its terminal was closed
    ago(store, 3600)
    assert [state(x) for x in (stuck, waiting)] == ["failed", "failed"] and store.roster_of(lead)["used"] == 0


@pytest.mark.parametrize("error,uncertain", [(httpx.ConnectError("no"), False), (httpx.ReadTimeout("slow"), True)])
def test_switchboard_not_answering_is_not_a_refusal(error, uncertain):
    import asyncio

    def fail(request):
        raise error

    sb = switchboard.SwitchboardClient("http://sb", None, transport=httpx.MockTransport(fail))
    out = asyncio.run(sb.launch({"agent": "pi", "cwd": "/w", "launch_id": "lch_1"}))
    assert out["ok"] is False and out.get("uncertain", False) is uncertain and time.time()


def test_only_a_switchboard_that_stays_away_is_logged(caplog, monkeypatch):
    import asyncio

    now, up = [1000.0], [False]
    monkeypatch.setattr(switchboard.time, "monotonic", lambda: now[0])

    def answer(request):
        if up[0]:
            return httpx.Response(200, json=[])
        raise httpx.ConnectError("All connection attempts failed")

    async def reads(*steps):
        sb = switchboard.SwitchboardClient("http://sb", None, transport=httpx.MockTransport(answer))
        for seconds, state in steps:
            now[0] += seconds
            up[0] = state
            assert (await sb.sessions() is not None) is state

    caplog.set_level("INFO", logger="relay.switchboard")
    asyncio.run(reads(*[(10, False), (10, False), (10, True)] * 5))  # restarts, however many
    assert caplog.records == []
    asyncio.run(reads(*[(10, False)] * 12, (10, True), (10, False), (10, True)))
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "Switchboard not readable for 60 s now (All connection attempts failed); using Relay's own names"),
        ("INFO", "Switchboard is readable again, after 120 s")]


@pytest.mark.markdown
def test_markdown(store):
    from relay import agentview

    lead = lead_of(store)
    view = agentview.view(store, lead)
    said = view._list_teammates(store.roster_of(lead))
    assert "Places taken: 0 of 3" in said and "claude (default), claude 2, codex" in said and "/work" in said
    assert "Nobody was started" in view._start_teammate(store.start_teammate(lead, "random", "a"))
    assert "Hired new: yes" in view._start_teammate(store.start_teammate(lead, "auto", "b"))


def test_the_page_lists_only_leads_and_sets_folders_and_harnesses(store):
    from fastapi.testclient import TestClient

    from relay.api import create_app

    lead, other = lead_of(store), agent(store, 2, "sb2")
    http = TestClient(create_app(store, switchboard_url=None))
    assert http.put(f"/ui/teams/leads/{lead}/folder", json={"folder": "/w"}).json()["folder"] == "/w"
    assert http.put("/ui/settings/team_harnesses", json={"names": ["pi", "codex"]}).json() == {"team_harnesses": ["pi", "codex"]}
    rosters = http.get("/ui/teams").json()["rosters"]
    assert rosters["leads"] == [{"id": lead, "host": HOST, "folder": "/w", "own_folder": "/work", "set_folder": "/w"}]
    assert rosters["harnesses"] == ["pi", "codex"]
    store.set_participant_roles(other, ["lead"], actor=HUMAN_ID)
    assert [x["id"] for x in store.rosters()["leads"]] == [lead, other]
    store.add_teammate(lead, other)  # a teammate can't have a team
    assert [x["id"] for x in store.rosters()["leads"]] == [lead]


def test_a_session_from_before_can_still_name_a_harness(store):
    from fastapi.testclient import TestClient

    from relay.api import create_app

    lead = lead_of(store)
    token = store._one("SELECT token FROM shims WHERE participant_id = ?", (lead,))["token"]
    r = TestClient(create_app(store, switchboard_url=None)).post("/v1/team/launches", headers={"Authorization": f"Bearer {token}"},
                                                                json={"mode": "auto", "idempotency_key": "a", "profile": "pi"})
    assert r.status_code == 200 and launched(store, {"launch_id": store.get_launch_status(lead, "a")["launch_id"]})[1] == "pi"


def test_a_hire_gets_a_first_prompt_until_it_has_joined(store):
    lead = lead_of(store)
    launch = store.start_teammate(lead, "auto", "a", brief="Task A")
    assert store.team_requests(HOST, [])["prompts"] == []  # no terminal yet
    store.launch_result(launch["launch_id"], True, "sb5")
    first, again = (store.team_requests(HOST, running("sb5"))["prompts"] for _ in range(2))
    assert first == again and [(p["launch_id"], p["session_id"]) for p in first] == [(launch["launch_id"], "sb5")]
    assert lead in first[0]["text"] and "Task A" not in first[0]["text"]
    pid = agent(store, 5, "sb5")
    assert store.team_requests(HOST, running("sb5"))["prompts"] == []
    # One that is resumed has a conversation already.
    offline(store, pid)
    ago(store, 700)
    back = store.start_teammate(lead, "existing", "b", member_id=pid)
    store.team_requests(HOST, [])
    store.launch_result(back["launch_id"], True, "sb6")
    assert store.team_requests(HOST, running("sb6"))["prompts"] == []


def test_the_first_prompt_goes_through_switchboards_delivery_route():
    import asyncio
    import json

    seen = []

    def answer(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(202 if len(seen) == 1 else 503, json={"error": "not connected"})

    sb = switchboard.SwitchboardClient("http://sb", "t", transport=httpx.MockTransport(answer))
    req = {"launch_id": "lch_1", "session_id": "s1", "text": "hi"}
    assert asyncio.run(sb.prompt(req)) is None and "503" in asyncio.run(sb.prompt(req))
    assert seen[0] == seen[1] == ("/sessions/s1/deliveries", {"content": "hi", "idempotencyKey": "relay-first-lch_1"})
