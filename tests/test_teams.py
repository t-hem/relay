import pytest

from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, NotFound, RelayError, Store

HOST = "h"


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n, sb_session=None):
    pid = store.session_start("claude-code", HOST, f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", HOST, [100 + n])
    if sb_session:
        with store.tx() as c:
            c.execute("UPDATE participants SET sb_session_id = ?, sb_agent = 'claude', sb_cwd = '/work' WHERE id = ?",
                      (sb_session, pid))
    return pid


def lead_of(store, n=1):
    lead = agent(store, n, "sb-lead")
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    return lead


def test_hiring_needs_an_approved_profile_and_correlates_the_new_session(store):
    lead = lead_of(store)
    with pytest.raises(RelayError) as err:
        store.start_teammate(lead, "new", "hire-1", profile="lumi-claude")
    assert "approved: none" in str(err.value)
    store.save_profile("lumi-claude", HOST, "claude", "/home/thomas/lumi", "Lumi work")
    launch = store.start_teammate(lead, "new", "hire-1", profile="lumi-claude", brief="Review T1", application="Lumi")
    assert launch["state"] == "pending" and store.start_teammate(lead, "new", "hire-1", profile="lumi-claude")["launch_id"] == launch["launch_id"]

    out = store.team_requests(HOST, [])
    assert out["launches"] == [{"launch_id": launch["launch_id"], "agent": "claude", "cwd": "/home/thomas/lumi", "conversation_id": None}]
    assert store.team_requests(HOST, [])["launches"] == []  # handed out once
    store.launch_result(launch["launch_id"], True, "sb-new")
    assert store.get_launch_status(lead, "hire-1")["state"] == "launching"

    # Another session starting meanwhile doesn't get the membership; the launched one does.
    agent(store, 7, "sb-other")
    hired = agent(store, 2, "sb-new")
    store.team_requests(HOST, [{"id": "sb-new", "status": "running"}, {"id": "sb-other", "status": "running"}])
    status = store.get_launch_status(lead, launch["launch_id"])
    assert (status["state"], status["member_id"]) == ("started", hired)
    roster = store.list_teammates(lead)
    assert [(m["member_id"], m["availability"], m["application"]) for m in roster] == [(hired, "live", "Lumi")]
    # The brief waits until the new session listens for wakes, then wakes it.
    assert store.get_unread(Caller(hired)) == []
    with store.tx() as c:
        c.execute("UPDATE participants SET wake_listener_at = ? WHERE id = ?", (__import__("time").time(), hired))
    store.team_requests(HOST, [{"id": "sb-new", "status": "running"}])
    brief = store.get_unread(Caller(hired))
    assert [(m["body"], m["granted_delivery"]) for m in brief] == [("Review T1", "immediate")]


def test_existing_live_teammate_is_reused_and_an_offline_one_resumed(store):
    lead = lead_of(store)
    mate = agent(store, 2, "sb-mate")
    store.add_teammate(lead, mate)
    live = store.start_teammate(lead, "existing", "k1", member_id=mate, brief="Look at T3")
    assert live["state"] == "started" and store.team_requests(HOST, [])["launches"] == []
    with store.tx() as c:
        c.execute("UPDATE participants SET last_seen = 0 WHERE id = ?", (mate,))
    assert store.list_teammates(lead)[0]["availability"] == "offline"
    again = store.start_teammate(lead, "existing", "k2", member_id=mate)
    req = store.team_requests(HOST, [])["launches"][0]
    assert req["launch_id"] == again["launch_id"] and req["conversation_id"] == "s2" and req["cwd"] == "/work"


def test_random_picks_only_idle_resumable_teammates(store):
    lead = lead_of(store)
    busy, idle = agent(store, 2, "sb-a"), agent(store, 3, "sb-b")
    for m in (busy, idle):
        store.add_teammate(lead, m)
    store.create_task(busy, "Busy with the parser")
    assert store.start_teammate(lead, "random", "r1")["member_id"] == idle
    store.create_task(idle, "Now busy too")
    assert store.start_teammate(lead, "random", "r2")["state"] == "no_candidate"


def test_stop_waits_for_the_host_and_keeps_the_roster(store):
    lead = lead_of(store)
    mate = agent(store, 2, "sb-mate")
    store.add_teammate(lead, mate)
    assert store.stop_teammate(lead, mate)["state"] == "stopping"
    assert store.team_requests(HOST, [{"id": "sb-mate", "status": "running"}])["stops"] == [{"member_id": mate, "session_id": "sb-mate"}]
    store.team_requests(HOST, [])  # the session is gone
    with store.tx() as c:
        c.execute("UPDATE participants SET last_seen = 0 WHERE id = ?", (mate,))
    assert store.list_teammates(lead)[0]["availability"] == "stopped"
    assert store.get_participant(mate)["keep_active"] is None  # stop never touches persistence


def test_only_leads_manage_only_their_own_team_and_teams_dont_nest(store):
    lead, other_lead = lead_of(store, 1), lead_of(store, 4)
    mate, outsider = agent(store, 2, "sb-mate"), agent(store, 3)
    store.add_teammate(lead, mate)
    with pytest.raises(NotFound):
        store.stop_teammate(other_lead, mate)
    with pytest.raises(NotFound):
        store.start_teammate(other_lead, "existing", "x", member_id=mate)
    with pytest.raises(Forbidden):
        store.start_teammate(outsider, "random", "y")  # no team.resume
    store.set_participant_roles(mate, ["lead"], actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.start_teammate(mate, "random", "z")  # a teammate, even with the lead role
    assert not store.effective_permissions(mate)["permissions"]["team.spawn"]["allowed"]
    with pytest.raises(RelayError):
        store.add_teammate(mate, outsider)  # teams don't nest
    # A teammate sees its own team; the lead sets its profile.
    assert [m["member_id"] for m in store.list_teammates(mate)] == [mate]
    store.set_profile(mate, responsibilities="parser", actor=lead)
    assert store.get_participant(mate)["responsibilities_source"] == "lead"
    with pytest.raises(Forbidden):
        store.set_profile(mate, application="x", actor=other_lead)


def test_a_launch_whose_session_dies_is_reported_failed(store):
    lead = lead_of(store)
    store.save_profile("pp", HOST, "claude", "/w")
    launch = store.start_teammate(lead, "new", "k", profile="pp")
    store.team_requests(HOST, [])
    store.launch_result(launch["launch_id"], False, error="Switchboard refused the launch: unknown agent")
    assert store.get_launch_status(lead, "k")["state"] == "failed"
