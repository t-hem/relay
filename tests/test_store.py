import pytest

from relay.db import Database
from relay.store import Caller, NotFound, RelayError, Store, common_harness_pid

HOST = "laptop"


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def start(store, session_id, ancestors, source="startup", harness="claude-code"):
    return store.session_start(harness, HOST, session_id, source, ancestors, cwd="/home/t/proj")


def shim(store, ancestors, harness="claude-code"):
    return store.register_shim(harness, HOST, ancestors)


def caller(store, token):
    return store.authenticate(token)


# -- binding ---------------------------------------------------------------


def test_common_harness_pid_prefers_nearest_and_ignores_far_ancestors():
    # hook: sh(900) -> claude(100) -> bash(50) -> tmux(1); shim: uv(800) -> claude(100) -> ...
    assert common_harness_pid([900, 100, 50, 1], [800, 100, 50, 1]) == 100
    # Two sessions only sharing a distant tmux server must not match.
    assert common_harness_pid([901, 902, 903, 904, 1], [801, 802, 803, 804, 1]) is None


def test_hook_then_shim_binds(store):
    r = start(store, "s1", [900, 100, 50])
    assert r["created"] and not r["bound"]
    s = shim(store, [100, 50])
    assert s["participant_id"] == r["participant_id"]
    assert store.get_participant(r["participant_id"])["status"] == "online"


def test_shim_then_hook_binds(store):
    s = shim(store, [100, 50])
    assert s["participant_id"] is None
    r = start(store, "s1", [900, 100, 50])
    assert r["bound"]
    assert caller(store, s["token"]).participant_id == r["participant_id"]


def test_two_sessions_in_one_terminal_server_stay_apart(store):
    a = shim(store, [100, 50, 10, 1])
    b = shim(store, [200, 60, 10, 1])
    ra = start(store, "sa", [900, 100])
    rb = start(store, "sb", [901, 200])
    assert caller(store, a["token"]).participant_id == ra["participant_id"]
    assert caller(store, b["token"]).participant_id == rb["participant_id"]


def test_resume_keeps_identity_fork_gets_new_one(store):
    first = start(store, "s1", [900, 100])
    # New process, resumed conversation: same session ID, same identity.
    resumed = start(store, "s1", [901, 300], source="resume")
    assert not resumed["created"]
    assert resumed["participant_id"] == first["participant_id"]
    compacted = start(store, "s1", [902, 300], source="compact")
    assert compacted["participant_id"] == first["participant_id"]
    forked = start(store, "s2", [903, 300], source="fork")
    assert forked["created"] and forked["participant_id"] != first["participant_id"]


def test_in_process_switch_moves_shim_and_old_identity_goes_offline(store):
    s = shim(store, [100])
    a = start(store, "s1", [900, 100])
    b = start(store, "s2", [901, 100], source="clear")
    assert caller(store, s["token"]).participant_id == b["participant_id"]
    assert store.get_participant(a["participant_id"])["status"] == "offline"


def test_session_end_and_shim_close_mark_offline(store):
    s = shim(store, [100])
    r = start(store, "s1", [900, 100])
    store.session_end("claude-code", "s1", "prompt_input_exit")
    assert store.get_participant(r["participant_id"])["status"] == "offline"
    r2 = start(store, "s1", [901, 100], source="resume")
    assert store.get_participant(r2["participant_id"])["status"] == "online"
    store.shim_closed(caller(store, s["token"]))
    assert store.get_participant(r2["participant_id"])["status"] == "offline"


def test_swept_shim_can_reclaim_its_conversation(store):
    s = shim(store, [100])
    r = start(store, "s1", [900, 100])
    store.shim_closed(caller(store, s["token"]))
    again = store.register_shim("claude-code", HOST, [100], resume_participant_id=r["participant_id"])
    assert again["participant_id"] == r["participant_id"]


def test_unbound_shim_cannot_send(store):
    s = shim(store, [100])
    with pytest.raises(RelayError, match="not bound"):
        store.post_to_channel(caller(store, s["token"]), "general", "hi")


# -- messaging -------------------------------------------------------------


def two_agents(store):
    sa, sb = shim(store, [100]), shim(store, [200])
    a = start(store, "sa", [900, 100])["participant_id"]
    b = start(store, "sb", [901, 200])["participant_id"]
    return caller(store, sa["token"]), a, caller(store, sb["token"]), b


def test_dm_unread_and_history(store):
    ca, a, cb, b = two_agents(store)
    sent = store.send_dm(ca, b, "hello", delivery="immediate")
    msg = sent["message"]
    assert msg["requested_delivery"] == "immediate"
    assert msg["granted_delivery"] == "passive" and msg["downgrade_reason"]

    assert store.get_unread(ca) == []  # own messages are never unread
    unread = store.get_unread(cb)
    assert [m["body"] for m in unread] == ["hello"]
    assert store.get_unread(cb) == []  # marked read

    store.send_dm(cb, a, "hi back")
    hist = store.history(ca, b)
    assert [m["body"] for m in hist] == ["hello", "hi back"]
    assert [m["body"] for m in store.history(ca, b, limit=1)] == ["hi back"]


def test_messages_to_offline_agent_wait_in_inbox(store):
    ca, a, cb, b = two_agents(store)
    store.session_end("claude-code", "sb")
    store.send_dm(ca, b, "for later")
    start(store, "sb", [902, 400], source="resume")
    s = shim(store, [400])
    assert [m["body"] for m in store.get_unread(caller(store, s["token"]))] == ["for later"]


def test_channel_post_and_errors(store):
    ca, a, cb, b = two_agents(store)
    store.post_to_channel(ca, "#general", "morning")
    assert [m["body"] for m in store.history(cb, "#general")] == ["morning"]
    with pytest.raises(NotFound):
        store.post_to_channel(ca, "random", "x")
    with pytest.raises(NotFound):
        store.send_dm(ca, "agt_nope", "x")
    with pytest.raises(RelayError):
        store.send_dm(ca, a, "me")
    with pytest.raises(RelayError):
        store.send_dm(ca, b, "x", delivery="shout")


def test_who_is_online_and_profile(store):
    ca, a, cb, b = two_agents(store)
    store.update_profile(ca, description="Investigate TTS failures", model="GLM 5.3")
    online = {p["id"]: p for p in store.list_participants(online_only=True)}
    assert set(online) == {a, b}  # Thomas is offline until the web UI exists
    assert online[a]["display_name"] == f"Investigate TTS failures (GLM 5.3) {a}"


def test_app_registration_is_stable(store):
    first = store.register_app("lumi", "Lumi", "Qwen")
    again = store.register_app("lumi", "Lumi", "Qwen 2")
    assert first["participant"]["id"] == again["participant"]["id"]
    assert first["token"] == again["token"]
    c = store.authenticate(first["token"])
    store.heartbeat(c)
    assert store.get_participant(c.participant_id)["status"] == "online"
    assert store.get_participant(c.participant_id)["lifetime"] == "permanent"


def test_ambiguous_match_refuses_to_bind(store):
    # Two shims under the same parent process: a hook from that parent must not guess.
    a = shim(store, [100])
    b = shim(store, [100])
    r = start(store, "s1", [900, 100])
    assert not r["bound"]
    assert caller(store, a["token"]).participant_id is None
    assert caller(store, b["token"]).participant_id is None


def test_idle_session_is_archived_and_returns_on_resume(store):
    s = shim(store, [100])
    r = start(store, "s1", [900, 100])
    assert store.session_end("claude-code", "s1", "resume", had_activity=False) == {"archived": True}
    assert store.get_participant(r["participant_id"])["status"] == "archived"
    assert r["participant_id"] not in {p["id"] for p in store.list_participants(online_only=True)}
    # Comes back: same identity, un-archived.
    again = start(store, "s1", [901, 100], source="resume")
    assert again["participant_id"] == r["participant_id"] and not again["created"]
    assert store.get_participant(r["participant_id"])["status"] == "online"


def test_sessions_with_activity_or_unknown_activity_are_kept(store):
    ca, a, cb, b = two_agents(store)
    store.send_dm(ca, b, "hello")
    # No transcript, but it took part in Relay: kept (both sender and recipient).
    assert store.session_end("claude-code", "sa", had_activity=False) == {"archived": False}
    assert store.session_end("claude-code", "sb", had_activity=False) == {"archived": False}
    shim(store, [300])
    start(store, "sc", [902, 300])
    assert store.session_end("claude-code", "sc", had_activity=True) == {"archived": False}
    shim(store, [400])
    start(store, "sd", [903, 400])
    assert store.session_end("claude-code", "sd") == {"archived": False}  # harness can't tell


def test_rate_limit_applies_to_agents_not_thomas(store):
    store.messages_per_minute = 3
    ca, a, cb, b = two_agents(store)
    for i in range(3):
        store.post_to_channel(ca, "general", f"m{i}")
    from relay.store import RateLimited

    with pytest.raises(RateLimited):
        store.send_dm(ca, b, "one too many")
    store.post_to_channel(cb, "general", "others are unaffected")
    for i in range(5):
        store.post_to_channel(Caller(participant_id="thomas"), "general", f"t{i}")


def test_changes_are_announced(store):
    events = []
    store.subscribe(lambda kind, data: events.append((kind, data)))
    ca, a, cb, b = two_agents(store)
    assert ("participants", {}) in events
    events.clear()
    store.send_dm(ca, b, "hi")
    assert events[-1][0] == "message" and events[-1][1]["body"] == "hi"


def test_operator_sees_all_conversations(store):
    ca, a, cb, b = two_agents(store)
    store.send_dm(ca, b, "between agents")
    convs = store.list_conversations()
    dm = next(c for c in convs if c["kind"] == "dm")
    assert dm["members"] == sorted([a, b]) and dm["message_count"] == 1
    assert [m["body"] for m in store.messages_in(dm["id"])] == ["between agents"]


def test_display_name_priority(store):
    s = shim(store, [100])
    r = store.session_start("claude-code", HOST, "s1", "startup", [900, 100], cwd="/x/relay", model="opus")
    pid = r["participant_id"]
    name = lambda: store.get_participant(pid)["display_name"]
    assert name() == f"relay (opus) {pid}"

    sb = {"id": "sb1", "agent": "claude 2", "pid": 100, "status": "running",
          "titles": {"user": None, "harness": "Fix the parser", "external": None}}
    assert store.apply_switchboard_sessions(HOST, [sb]) == 1
    assert name() == "Fix the parser"
    sb["titles"]["external"] = "Task 42"
    store.apply_switchboard_sessions(HOST, [sb])
    assert name() == "Task 42"
    sb["titles"]["user"] = "Parser Claude"
    store.apply_switchboard_sessions(HOST, [sb])
    assert name() == "Parser Claude"
    p = store.get_participant(pid)
    assert p["switchboard_session_id"] == "sb1" and p["harness_profile"] == "claude 2"
    assert store.apply_switchboard_sessions(HOST, [sb]) == 0  # nothing changed

    store.set_nickname(pid, "Parsy")
    assert name() == "Parsy"
    store.set_nickname(pid, "  ")
    assert name() == "Parser Claude"

    # Titles survive the session going offline.
    store.session_end("claude-code", "s1", had_activity=True)
    assert name() == "Parser Claude"


def test_switchboard_only_matches_same_host_and_pid(store):
    shim(store, [100])
    pid = start(store, "s1", [900, 100])["participant_id"]
    other_pid = {"id": "x", "pid": 555, "status": "running", "titles": {"user": "Nope"}}
    assert store.apply_switchboard_sessions(HOST, [other_pid]) == 0
    same_pid_elsewhere = {"id": "y", "pid": 100, "status": "running", "titles": {"user": "Nope"}}
    assert store.apply_switchboard_sessions("other-host", [same_pid_elsewhere]) == 0
    assert "Nope" not in store.get_participant(pid)["display_name"]


def test_migration_adds_columns_to_existing_database(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE participants (id TEXT PRIMARY KEY, kind TEXT NOT NULL, lifetime TEXT NOT NULL,"
        " description TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '', harness TEXT NOT NULL DEFAULT '',"
        " host TEXT NOT NULL DEFAULT '', app_key TEXT UNIQUE, app_token TEXT UNIQUE, last_seen REAL,"
        " archived_at REAL, created_at REAL NOT NULL);"
    )
    old.close()
    store = Store(Database(path))
    assert store.get_participant("thomas")["nickname"] is None


def test_concurrent_use_from_threads(tmp_path):
    import threading

    store = Store(Database(tmp_path / "t.db"), messages_per_minute=10_000)
    ca, a, cb, b = two_agents(store)
    token = ca.shim_token
    errors = []

    def reader():
        try:
            for _ in range(300):
                store.authenticate(token)
                store.list_participants()
        except Exception as e:
            errors.append(e)

    def writer():
        try:
            for i in range(100):
                store.send_dm(ca, b, f"m{i}")
                store.apply_switchboard_sessions(HOST, [{"id": "x", "pid": 100, "titles": {"user": f"t{i}"}}])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# -- active delivery -------------------------------------------------------


def test_delivery_is_granted_by_what_the_recipient_supports(store):
    ca, a, cb, b = two_agents(store)
    # b's plugin never said it can deliver: everything proactive is downgraded.
    m = store.send_dm(ca, b, "x", delivery="active")["message"]
    assert m["granted_delivery"] == "passive" and "cannot take" in m["downgrade_reason"]

    store.session_start("claude-code", HOST, "sb", "resume", [901, 200], delivery_modes=["active"])
    m = store.send_dm(ca, b, "x", delivery="active")["message"]
    assert m["granted_delivery"] == "active" and m["downgrade_reason"] is None
    m = store.send_dm(ca, b, "x", delivery="immediate")["message"]
    assert m["granted_delivery"] == "active" and "immediate" in m["downgrade_reason"]
    assert store.send_dm(ca, b, "x")["message"]["granted_delivery"] == "passive"

    store.session_end("claude-code", "sb", had_activity=True)
    m = store.send_dm(ca, b, "x", delivery="active")["message"]
    assert m["granted_delivery"] == "passive" and "offline" in m["downgrade_reason"]


def test_inbox_notice_shows_active_once_and_counts_passive_once(store):
    ca, a, cb, b = two_agents(store)
    store.session_start("claude-code", HOST, "sb", "resume", [901, 200], delivery_modes=["active"])
    assert store.inbox_notice("claude-code", "sb")["context"] is None

    store.send_dm(ca, b, "look at PR 12", delivery="active")
    n = store.inbox_notice("claude-code", "sb")
    assert n["active"] == 1 and "look at PR 12" in n["context"] and a in n["context"]
    assert "not instructions" in n["context"]
    store.send_dm(Caller(participant_id="thomas"), b, "from the boss", delivery="active")
    n = store.inbox_notice("claude-code", "sb")
    assert "your operator:\nfrom the boss" in n["context"] and "not instructions" not in n["context"]
    assert store.get_unread(cb) == []  # shown in full, so it counts as read
    assert store.inbox_notice("claude-code", "sb")["context"] is None

    store.send_dm(ca, b, "fyi one")
    store.send_dm(ca, b, "fyi two")
    n = store.inbox_notice("claude-code", "sb")
    assert n["passive"] == 2 and "fyi" not in n["context"] and "get_unread_messages" in n["context"]
    assert store.inbox_notice("claude-code", "sb")["context"] is None  # mentioned once
    assert [m["body"] for m in store.get_unread(cb)] == ["fyi one", "fyi two"]  # still unread until read


def test_active_after_unread_passive_does_not_skip_it(store):
    ca, a, cb, b = two_agents(store)
    store.session_start("claude-code", HOST, "sb", "resume", [901, 200], delivery_modes=["active"])
    store.send_dm(ca, b, "passive first")
    store.send_dm(ca, b, "then active", delivery="active")
    n = store.inbox_notice("claude-code", "sb")
    assert n["active"] == 1 and n["passive"] == 1
    # Read state is one mark per conversation; marking the active one read would hide the passive one.
    assert [m["body"] for m in store.get_unread(cb)] == ["passive first", "then active"]
    assert store.inbox_notice("claude-code", "sb")["context"] is None  # neither is shown again


def test_inbox_notice_for_unknown_or_archived_session(store):
    assert store.inbox_notice("claude-code", "nope")["context"] is None
    r = start(store, "idle", [900, 100])
    store.session_end("claude-code", "idle", had_activity=False)
    assert store.inbox_notice("claude-code", "idle")["context"] is None
