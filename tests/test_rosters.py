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
    s = Store(Database(":memory:"))
    s.save_profile("relay-pi", HOST, "pi", "/work")
    return s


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
    store.save_profile("relay-pi", HOST, "pi", "/work")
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


def test_which_configuration(store):
    lead, other = lead_of(store, 1), lead_of(store, 2)
    store.set_profile(lead, application="Lumi")
    store.save_profile("lumi-a", HOST, "claude", "/lumi", allowed_applications=["lumi"])
    store.save_profile("mine", HOST, "claude", "/x", allowed_leads=[lead])
    names = lambda who: [p["name"] for p in store.roster_of(who)["launch_configurations"]]  # noqa: E731
    assert names(lead) == ["lumi-a", "mine", "relay-pi"] and names(other) == ["relay-pi"]
    with pytest.raises(RelayError, match="lumi-a, mine, relay-pi"):
        store.start_teammate(lead, "auto", "a")
    assert store.start_teammate(other, "auto", "a")["profile"] == "relay-pi"  # the only one
    with pytest.raises(RelayError, match="no approved launch configuration 'mine'"):
        store.start_teammate(other, "new", "b", profile="mine")
    store.save_profile("mine", HOST, "claude", "/x", allowed_leads=[lead], is_default=True)
    assert store.start_teammate(lead, "auto", "c")["profile"] == "mine"
    assert store.start_teammate(lead, "auto", "d", profile="lumi-a")["profile"] == "lumi-a"
    store.save_profile("relay-pi", HOST, "pi", "/work", allowed_leads=["agt_gone"])  # whoever it was for is gone: still nobody else's
    assert names(other) == []
    with pytest.raises(RelayError, match="ask Thomas"):
        lone = lead_of(store, 3)
        store.start_teammate(lone, "auto", "e")
    mate = agent(store, 7, "sb-m")
    store.add_teammate(lone, mate)
    assert store.start_teammate(lone, "auto", "f")["member_id"] == mate


def test_a_teammate_cannot_hire_and_an_empty_roster_has_no_random_choice(store):
    lead = lead_of(store)
    assert store.start_teammate(lead, "random", "a")["state"] == "no_candidate"
    mate = agent(store, 2, "sb2")
    store.add_teammate(lead, mate)
    store.set_participant_roles(mate, ["lead"], actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.start_teammate(mate, "auto", "b")
    assert store.roster_of(mate)["limit"] is None and store.roster_of(mate)["launch_configurations"] == []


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
    store.save_profile("relay-pi", HOST, "pi", "/work")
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


@pytest.mark.markdown
def test_markdown(store):
    from relay import agentview

    lead = lead_of(store)
    view = agentview.view(store, lead)
    said = view._list_teammates(store.roster_of(lead))
    assert "Places taken: 0 of 3" in said and "- relay-pi · pi · h · /work" in said
    assert "Nobody was started" in view._start_teammate(store.start_teammate(lead, "random", "a"))
    assert "Hired new: yes" in view._start_teammate(store.start_teammate(lead, "auto", "b"))


def test_the_page_saves_who_may_use_a_configuration(store):
    from fastapi.testclient import TestClient

    from relay.api import create_app

    lead = lead_of(store)
    http = TestClient(create_app(store, switchboard_url=None))
    r = http.put("/ui/profiles/mine", json={"host": HOST, "agent": "pi", "cwd": "/w", "allowed_leads": [lead],
                                            "allowed_applications": ["Lumi"], "is_default": True})
    assert r.status_code == 200, r.text
    saved = next(p for p in http.get("/ui/teams").json()["profiles"] if p["name"] == "mine")
    assert (saved["allowed_leads"], saved["allowed_applications"], saved["is_default"]) == ([lead], ["Lumi"], True)
