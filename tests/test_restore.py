import pytest

from relay import restore, store as store_mod
from relay.db import Database
from relay.store import RelayError, Store

HOST = "laptop"


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(restore, "_now", c)
    monkeypatch.setattr(store_mod, "_now", c)
    return c


@pytest.fixture
def store(clock):
    return Store(Database(":memory:"))


def agent(store, conv="c1", sb_agent="claude 2", online=False):
    """An agent last seen in a Switchboard terminal on HOST."""
    pid = store.session_start("claude-code", HOST, conv, "startup", [900], cwd="/home/t/proj")["participant_id"]
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_agent = ? WHERE id = ?", (sb_agent, pid))
    if online:
        store.session_heartbeat("claude-code", conv)
    else:
        store.session_end("claude-code", conv, had_activity=True)
    return pid


def keep(store, pid):
    return store.get_participant(pid)["keep_active"]


def test_only_switchboard_agents_can_be_kept_active(store):
    pid = store.session_start("claude-code", HOST, "c0", "startup", [900], cwd="/x")["participant_id"]
    with pytest.raises(RelayError, match="Switchboard terminal"):
        store.set_keep_active(pid, True)
    with pytest.raises(RelayError, match="only agents"):
        store.set_keep_active("thomas", True)


def test_an_offline_host_is_never_asked_and_shows_waiting(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    assert keep(store, pid)["state"] == "waiting_host"
    assert "yet" in keep(store, pid)["detail"]
    # Another host reporting does not count for this one.
    assert store.reconcile_restores("other-host", []) == []
    assert keep(store, pid)["state"] == "waiting_host"
    # The host reports: one request, with the saved target.
    [req] = store.reconcile_restores(HOST, [])
    assert req["participant_id"] == pid and req["agent"] == "claude 2" and req["harness"] == "claude"
    assert req["conversation_id"] == "c1" and req["cwd"] == "/home/t/proj"
    assert req["restore_id"].startswith(f"relay-restore-{pid}-")
    # It stops reporting: back to waiting, and nothing more is sent anywhere.
    clock.t += restore.HOST_STALE + 1
    assert keep(store, pid)["state"] == "waiting_host" and "lately" in keep(store, pid)["detail"]


def test_requests_are_not_repeated_while_a_launch_is_pending(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    [req] = store.reconcile_restores(HOST, [])
    for _ in range(5):
        clock.t += 10
        assert store.reconcile_restores(HOST, []) == []
    assert keep(store, pid)["state"] == "restoring"
    # The terminal appears, then reports the conversation it opened.
    starting = {"id": "s1", "status": "running", "createdAt": clock.t * 1000, "resume": {"conversationId": "c1"}}
    assert store.reconcile_restores(HOST, [starting]) == []
    assert keep(store, pid)["state"] == "starting"
    starting["conversation"] = {"harness": "claude", "id": "c1", "profile": ""}
    store.reconcile_restores(HOST, [starting])
    assert keep(store, pid)["state"] == "running"


def test_every_exit_is_restored_until_the_setting_is_off(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    live = {"id": "s1", "status": "running", "conversation": {"harness": "claude", "id": "c1"}}
    assert store.reconcile_restores(HOST, [live]) == []
    assert keep(store, pid)["state"] == "running"
    # /exit, a closed terminal or a crash all look the same: the terminal is gone.
    clock.t += 20
    assert len(store.reconcile_restores(HOST, [])) == 1
    store.set_keep_active(pid, False)
    assert keep(store, pid) is None
    clock.t += 3600
    assert store.reconcile_restores(HOST, []) == []


def test_an_agent_online_elsewhere_is_left_alone(store):
    pid = agent(store, online=True)
    store.set_keep_active(pid, True)
    assert store.reconcile_restores(HOST, []) == []
    assert keep(store, pid)["state"] == "running"
    assert "outside" in keep(store, pid)["detail"]


def test_a_wrong_conversation_needs_attention_and_is_not_relaunched(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    store.reconcile_restores(HOST, [])
    wrong = {"id": "s1", "status": "running", "createdAt": clock.t * 1000, "resume": {"conversationId": "c1"},
             "conversation": {"harness": "claude", "id": "other"}}
    store.reconcile_restores(HOST, [wrong])
    k = keep(store, pid)
    assert k["state"] == "needs_attention" and "other" in k["detail"]
    clock.t += 3600
    assert store.reconcile_restores(HOST, []) == []
    # A manual retry starts over.
    store.retry_restore(pid)
    assert len(store.reconcile_restores(HOST, [])) == 1


def test_transient_failures_back_off_and_stop_at_the_cap(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    for attempt in range(1, restore.MAX_ATTEMPTS + 1):
        [req] = store.reconcile_restores(HOST, [])
        store.restore_result(req["restore_id"], False, error="Switchboard unreachable")
        assert keep(store, pid)["state"] == "retrying"
        clock.t += restore.backoff(attempt) - 1
        assert store.reconcile_restores(HOST, []) == []  # not before the delay
        clock.t += 1
    store.reconcile_restores(HOST, [])
    k = keep(store, pid)
    assert k["state"] == "needs_attention" and "gave up" in k["detail"] and "unreachable" in k["detail"]


def test_a_refused_launch_needs_attention_at_once(store):
    pid = agent(store)
    store.set_keep_active(pid, True)
    [req] = store.reconcile_restores(HOST, [])
    store.restore_result(req["restore_id"], False, error="agent is not installed on this host", status=400)
    assert keep(store, pid)["state"] == "needs_attention"


def test_a_terminal_that_exits_before_opening_counts_as_a_failure(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    [req] = store.reconcile_restores(HOST, [])
    store.restore_result(req["restore_id"], True, session_id="s1")
    dead = {"id": "s1", "status": "exited", "exitCode": 1, "idempotencyKey": req["restore_id"]}
    assert store.reconcile_restores(HOST, [dead]) == []  # backing off
    k = keep(store, pid)
    assert k["state"] == "retrying" and "exited (code 1)" in k["detail"]


def test_a_lost_request_is_retried_after_the_pending_timeout(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    [first] = store.reconcile_restores(HOST, [])
    clock.t += max(restore.PENDING_TIMEOUT, restore.backoff(1)) + 1
    [second] = store.reconcile_restores(HOST, [])
    assert second["restore_id"] != first["restore_id"]
    assert keep(store, pid)["attempts"] == 2


def test_launches_on_one_host_are_staggered(store, clock):
    a = agent(store, "c1")
    b = agent(store, "c2")
    store.set_keep_active(a, True)
    store.set_keep_active(b, True)
    assert len(store.reconcile_restores(HOST, [])) == 1
    clock.t += restore.LAUNCH_SPACING - 1
    assert store.reconcile_restores(HOST, []) == []
    clock.t += 1
    assert len(store.reconcile_restores(HOST, [])) == 1


def test_running_long_enough_resets_the_attempts(store, clock):
    pid = agent(store)
    store.set_keep_active(pid, True)
    store.reconcile_restores(HOST, [])
    live = {"id": "s1", "status": "running", "conversation": {"harness": "claude", "id": "c1"}}
    store.reconcile_restores(HOST, [live])
    assert keep(store, pid)["attempts"] == 1
    clock.t += restore.STABLE_AFTER
    store.reconcile_restores(HOST, [live])
    assert keep(store, pid)["attempts"] == 0


def test_restores_use_the_folder_the_terminal_was_launched_in(store):
    # The hook saw the conversation while its shell was in a subfolder.
    pid = store.session_start("claude-code", HOST, "c1", "compact", [900], cwd="/home/t/proj/memory")["participant_id"]
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_agent = 'claude', sb_cwd = '/home/t/proj' WHERE id = ?", (pid,))
    store.session_end("claude-code", "c1", had_activity=True)
    store.set_keep_active(pid, True)
    [req] = store.reconcile_restores(HOST, [])
    assert req["cwd"] == "/home/t/proj"


def test_a_saved_target_follows_its_terminals_folder(store):
    pid = agent(store)  # saved with the hook's folder, /home/t/proj
    store.set_keep_active(pid, True)
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_cwd = '/home/t/real' WHERE id = ?", (pid,))
    [req] = store.reconcile_restores(HOST, [])
    assert req["cwd"] == "/home/t/real"


def test_a_switchboard_that_ignores_resume_gets_its_stray_terminal_closed():
    import asyncio

    import httpx

    from relay.switchboard import SwitchboardClient

    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(201, json={"id": "fresh", "agent": "claude"})  # no "resume": an old daemon
        return httpx.Response(204)

    async def run():
        sb = SwitchboardClient("http://sb", "tok")
        sb.http = httpx.AsyncClient(base_url="http://sb", transport=httpx.MockTransport(handler))
        req = {"restore_id": "r1", "agent": "claude", "cwd": "/x", "conversation_id": "c1", "label": "L"}
        return await sb.restore(req)

    result = asyncio.run(run())
    assert not result["ok"] and result["status"] == 426 and "update and restart" in result["error"]
    assert calls == [("POST", "/sessions"), ("DELETE", "/sessions/fresh")]


def test_a_killed_terminal_is_restored_without_waiting_for_presence_to_lapse(store, clock):
    pid = agent(store, online=True)  # a kill sends nothing: presence still looks fresh
    store.set_keep_active(pid, True)
    live = {"id": "s1", "status": "running", "conversation": {"harness": "claude", "id": "c1"}}
    store.reconcile_restores(HOST, [live])
    assert keep(store, pid)["state"] == "running"
    clock.t += 5
    assert len(store.reconcile_restores(HOST, [])) == 1  # s1 is gone: restore now


def test_an_agent_whose_terminal_still_runs_is_left_alone(store):
    # An older terminal that reports no conversation, but is the one the agent runs in.
    pid = agent(store, online=True)
    with store.tx() as c:
        c.execute("UPDATE participants SET sb_session_id = 'old' WHERE id = ?", (pid,))
    store.set_keep_active(pid, True)
    assert store.reconcile_restores(HOST, [{"id": "old", "status": "running"}]) == []
