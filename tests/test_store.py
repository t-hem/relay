import pytest

from relay.db import Database
from relay.store import Caller, NotFound, RelayError, Store, common_harness_pid

HOST = "laptop"


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def start(store, session_id, ancestors, source="startup", harness="claude-code", **kw):
    return store.session_start(harness, HOST, session_id, source, ancestors, cwd="/home/t/proj", **kw)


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


def test_a_closing_sibling_shim_under_the_same_daemon_is_not_taken(store):
    # Two Claudes under Switchboard's terminal host (8086): the other one (300) has just
    # exited, but its shim is still listed. This one's hook (CLAUDE_PID 100, then sh 101)
    # reports before its own shim starts: it must wait for it, not take the sibling's.
    other = start(store, "other", [300, 301, 8086, 7796, 1])
    sibling = shim(store, [300, 8086, 7796, 1])
    assert sibling["participant_id"] == other["participant_id"]
    r = start(store, "s1", [100, 101, 8086, 7796, 1], source="resume")
    assert not r["bound"]
    assert caller(store, sibling["token"]).participant_id == other["participant_id"]
    own = shim(store, [100, 8086, 7796, 1])
    assert own["participant_id"] == r["participant_id"]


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
    with pytest.raises(RelayError, match="isn't identified yet"):
        store.post_to_channel(caller(store, s["token"]), "general", "hi")


# -- messaging -------------------------------------------------------------


def two_agents(store):
    sa, sb = shim(store, [100]), shim(store, [200])
    a = start(store, "sa", [900, 100])["participant_id"]
    b = start(store, "sb", [901, 200])["participant_id"]
    return caller(store, sa["token"]), a, caller(store, sb["token"]), b


def test_dm_unread_and_history(store):
    ca, a, cb, b = two_agents(store)
    sent = store.send_dm(ca, b, "hello")
    msg = sent["message"]
    assert msg["requested_delivery"] == "immediate"
    assert msg["granted_delivery"] == "normal" and msg["downgrade_reason"]

    assert store.get_unread(ca) == []  # own messages are never unread
    unread = store.get_unread(cb)
    assert [m["body"] for m in unread] == ["hello"]
    assert store.get_unread(cb) == []  # marked read

    store.send_dm(cb, a, "hi back")
    hist = store.history(ca, b)
    assert [m["body"] for m in hist] == ["hello", "hi back"]
    assert [m["body"] for m in store.history(ca, b, limit=1)] == ["hi back"]


def test_history_of_a_dm_by_username(store):
    ca, a, cb, b = two_agents(store)
    store.set_username(b, "Finch")
    store.send_dm(ca, b, "hello")
    for name in ("@Finch", "@finch", f"@{b}"):
        assert store.history(ca, name) == store.history(ca, b) != []
    store.set_username(b, "Rowan")
    assert [m["body"] for m in store.history(ca, "@Finch")] == ["hello"]  # an earlier name still leads there
    with pytest.raises(NotFound, match="nobody is called '@Nobody'"):
        store.history(ca, "@Nobody")


def test_a_participant_is_found_by_username(store):
    _, a, _, b = two_agents(store)
    store.set_username(b, "Finch")
    for name in ("@Finch", "@finch", f"@{b}", b):
        assert store.get_participant(name)["id"] == b
    store.set_username(b, "Rowan")
    assert store.get_participant("@Finch")["id"] == b  # an earlier name still leads there
    for name in ("@Nobody", "Finch"):  # without the @ it is an ID
        with pytest.raises(NotFound):
            store.get_participant(name)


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


def test_who_is_online_and_profile(store):
    ca, a, cb, b = two_agents(store)
    store.update_profile(ca, description="Investigate TTS failures", model="GLM 5.3")
    online = {p["id"]: p for p in store.list_participants(online_only=True)}
    assert set(online) == {a, b}  # Sam is offline until the web UI exists
    assert online[a]["display_name"] == "Temp • Unassigned"
    assert (online[a]["description"], online[a]["model"]) == ("Investigate TTS failures", "GLM 5.3")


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


def test_rate_limit_applies_to_agents_not_sam(store):
    store.messages_per_minute = 3
    ca, a, cb, b = two_agents(store)
    for i in range(3):
        store.post_to_channel(ca, "general", f"m{i}")
    from relay.store import RateLimited

    with pytest.raises(RateLimited):
        store.send_dm(ca, b, "one too many")
    store.post_to_channel(cb, "general", "others are unaffected")
    for i in range(5):
        store.post_to_channel(Caller(participant_id="sam"), "general", f"t{i}")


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


def test_switchboard_sessions_record_the_profile(store):
    shim(store, [100])
    pid = start(store, "s1", [900, 100])["participant_id"]
    sb = {"id": "sb1", "agent": "claude 2", "pid": 100, "status": "running", "titles": {"user": "Parser Claude"}}
    assert store.apply_switchboard_sessions(HOST, [sb]) == 1
    p = store.get_participant(pid)
    assert p["switchboard_session_id"] == "sb1" and p["harness_profile"] == "claude 2"
    assert "Parser" not in str(p)  # titles name nobody
    assert store.apply_switchboard_sessions(HOST, [sb]) == 0  # nothing changed


def test_switchboard_sessions_match_by_conversation(store):
    """relay-bridge reports the harness's PID, not the launcher's that Switchboard knows."""
    sb = {"id": "sb1", "agent": "claude 2", "pid": 100, "status": "running", "cwd": "/w", "conversation": {"harness": "claude", "id": "s1"}}
    pid = start(store, "s1", [142])["participant_id"]
    other = {**sb, "conversation": {"harness": "claude", "id": "s9"}}
    assert store.apply_switchboard_sessions(HOST, [other]) == 0
    assert store.apply_switchboard_sessions("other-host", [sb]) == 0
    assert store.apply_switchboard_sessions(HOST, [sb]) == 1
    p = store.get_participant(pid)
    assert (p["switchboard_session_id"], p["harness_profile"]) == ("sb1", "claude 2")
    assert store.apply_switchboard_sessions(HOST, [sb]) == 0


def test_the_directory_follows_the_harness(store):
    pid = store.session_start("claude-code", HOST, "s1", "startup", [100], cwd="/home/sam/a")["participant_id"]
    where = lambda: store.get_participant(pid)["directory"]
    assert where() == "/home/sam/a"
    events = []
    store.subscribe(lambda kind, data: events.append(kind))
    store.session_heartbeat("claude-code", "s1", "/home/sam/b")
    assert where() == "/home/sam/b" and "participants" in events  # open pages hear of it
    events.clear()
    store.session_heartbeat("claude-code", "s1", "/home/sam/b")
    store.session_heartbeat("claude-code", "s1")  # can't tell: keeps the last one known
    assert where() == "/home/sam/b" and events == []
    store.session_start("claude-code", HOST, "s1", "resume", [100], cwd="/home/sam/a")
    assert where() == "/home/sam/b"  # only the process itself says where it is now


def test_a_restarted_tool_process_finds_its_session_again(store):
    """Claude Code reconnecting its MCP servers in mid-session, with no hook and no answer from the Bridge."""
    first = shim(store, [100, 7])["token"]
    pid = start(store, "s1", [100])["participant_id"]
    other = start(store, "s2", [200])["participant_id"]
    store.shim_closed(caller(store, first))
    store.session_heartbeat("claude-code", "s1")
    assert shim(store, [100, 7])["participant_id"] == pid
    assert shim(store, [200, 7])["participant_id"] == other
    assert shim(store, [300, 7])["participant_id"] is None  # only the terminal is shared
    assert store.register_shim("claude-code", "other-host", [100, 7])["participant_id"] is None
    assert store.register_shim("pi", HOST, [100, 7])["participant_id"] is None


def test_an_unidentified_tool_process_is_linked_at_its_next_heartbeat(store):
    pid = start(store, "s1", [100])["participant_id"]
    store.db.conn.execute("DELETE FROM pending_bindings")
    store.db.conn.execute("UPDATE participants SET last_seen = NULL WHERE id = ?", (pid,))
    token = shim(store, [100, 7])["token"]
    assert store.heartbeat(caller(store, token)) == {"participant_id": None}  # offline: its PID may be reused
    store.session_heartbeat("claude-code", "s1")
    assert store.heartbeat(caller(store, token)) == {"participant_id": pid}
    assert caller(store, token).participant_id == pid


def test_an_unidentified_tool_process_is_logged_and_told_why(store, caplog, monkeypatch):
    import relay.store as rs
    caplog.set_level("INFO", logger="relay.identity")
    token = store.register_shim("claude-code", HOST, [100, 7], bridge_problem="forbidden: not verified")["token"]
    store.heartbeat(caller(store, token))
    assert not caplog.records  # a session that is only just starting is no news
    for _ in range(2):
        with pytest.raises(RelayError, match=f"nothing was done.*claude-code process 100 on {HOST}"):
            store.post_to_channel(caller(store, token), "general", "hi")
    assert [r.levelname for r in caplog.records] == ["WARNING"]  # once, not per call
    assert "process 100" in caplog.text and "forbidden: not verified" in caplog.text and token not in caplog.text
    now = rs._now()
    monkeypatch.setattr(rs, "_now", lambda: now + 61)
    store.heartbeat(caller(store, token)); store.heartbeat(caller(store, token))
    assert len(caplog.records) == 2 and "still waiting" in caplog.text
    store.db.conn.execute("UPDATE shims SET ancestors = '[101, 7]'")  # so that the session start itself doesn't link it
    pid = start(store, "s1", [100])["participant_id"]
    store.session_heartbeat("claude-code", "s1")
    store.db.conn.execute("UPDATE shims SET ancestors = '[100, 7]'")
    assert caller(store, token).participant_id == pid
    assert caplog.records[-1].levelname == "INFO" and f"to {pid}" in caplog.records[-1].getMessage()


def test_a_session_without_a_first_prompt_is_no_warning_until_a_call_is_refused(store, caplog, monkeypatch):
    import relay.store as rs
    caplog.set_level("INFO", logger="relay.identity")
    token = shim(store, [100, 7])["token"]
    now = rs._now()
    monkeypatch.setattr(rs, "_now", lambda: now + 61)
    store.heartbeat(caller(store, token)); store.heartbeat(caller(store, token))
    assert [r.levelname for r in caplog.records] == ["INFO"] and "first prompt" in caplog.text
    with pytest.raises(RelayError, match="nothing was done"):
        store.post_to_channel(caller(store, token), "general", "hi")
    assert [r.levelname for r in caplog.records] == ["INFO", "WARNING"]


def test_a_process_two_agents_reported_is_not_guessed(store):
    start(store, "s1", [100]); start(store, "s2", [100])
    store.db.conn.execute("DELETE FROM pending_bindings")
    assert shim(store, [100, 7])["participant_id"] is None


def test_a_model_switch_is_recorded(store):
    shim(store, [100])
    pid = start(store, "s1", [900, 100])["participant_id"]
    assert store.set_model("claude-code", "s1", "claude-opus-5-6") == {"changed": True}
    assert store.set_model("claude-code", "s1", "claude-opus-5-6") == {"changed": False}
    assert store.set_model("claude-code", "s1", "") == {"changed": False}
    assert store.get_participant(pid)["model"] == "claude-opus-5-6"


def test_switchboard_only_matches_same_host_and_pid(store):
    shim(store, [100])
    pid = start(store, "s1", [900, 100])["participant_id"]
    other_pid = {"id": "x", "pid": 555, "status": "running", "titles": {"user": "Nope"}}
    assert store.apply_switchboard_sessions(HOST, [other_pid]) == 0
    same_pid_elsewhere = {"id": "y", "pid": 100, "status": "running", "titles": {"user": "Nope"}}
    assert store.apply_switchboard_sessions("other-host", [same_pid_elsewhere]) == 0
    assert store.get_participant(pid)["switchboard_session_id"] is None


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
    assert store.get_participant("sam")["username"] is None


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
                store.apply_switchboard_sessions(HOST, [{"id": f"x{i}", "pid": 100}])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


# -- delivery --------------------------------------------------------------


def test_every_dm_wakes_where_it_can(store):
    ca, a, cb, b = two_agents(store)
    m = store.send_dm(ca, b, "x")["message"]
    assert m["requested_delivery"] == "immediate"
    assert m["granted_delivery"] == "normal" and "nothing is listening for wakes" in m["downgrade_reason"]
    store.wake_check("claude-code", "sb")  # the plugin's listener connects
    assert store.send_dm(ca, b, "x")["message"]["granted_delivery"] == "immediate"
    store.session_end("claude-code", "sb", had_activity=True)
    m = store.send_dm(ca, b, "x")["message"]
    assert m["granted_delivery"] == "normal" and "offline" in m["downgrade_reason"]


def test_inbox_notice_mentions_each_message_once_and_never_marks_read(store):
    ca, a, cb, b = two_agents(store)
    assert store.inbox_notice("claude-code", "sb")["context"] is None

    store.send_dm(ca, b, "secret plan one")
    store.send_dm(ca, b, "secret plan two")
    n = store.inbox_notice("claude-code", "sb")
    assert n["new"] == 2 and "You have 2 direct messages from" in n["context"] and a in n["context"]
    assert "secret" not in n["context"] and "get_unread_messages" in n["context"]
    assert store.inbox_notice("claude-code", "sb")["context"] is None  # mentioned once

    store.send_dm(Caller(participant_id="sam"), b, "from the boss")
    n = store.inbox_notice("claude-code", "sb")
    assert n["new"] == 1 and n["unread"] == 3 and "1 direct message from Sam, your operator" in n["context"]

    assert [m["body"] for m in store.get_unread(cb)] == ["secret plan one", "secret plan two", "from the boss"]
    store.send_dm(ca, b, "later")
    assert "You have 1 direct message from" in store.inbox_notice("claude-code", "sb")["context"]


def test_inbox_notice_for_unknown_or_archived_session(store):
    assert store.inbox_notice("claude-code", "nope")["context"] is None
    start(store, "idle", [900, 100])
    store.session_end("claude-code", "idle", had_activity=False)
    assert store.inbox_notice("claude-code", "idle")["context"] is None


def test_migration_renames_old_delivery_modes(tmp_path):
    db = Database(tmp_path / "r.db")
    s = Store(db)
    ca, a, cb, b = two_agents(s)
    s.send_dm(ca, b, "old")
    db.conn.execute("UPDATE messages SET requested_delivery = 'active', granted_delivery = 'passive'")
    db.conn.execute("UPDATE participants SET delivery_modes = 'active'")
    db.close()
    db = Database(tmp_path / "r.db")
    rows = db.conn.execute("SELECT requested_delivery, granted_delivery FROM messages").fetchall()
    assert [tuple(r) for r in rows] == [("normal", "normal")]
    assert db.conn.execute("SELECT delivery_modes FROM participants WHERE id = ?", (b,)).fetchone()[0] == ""


# -- harnesses with several MCP server processes ----------------------------


def test_vibe_binds_every_shim_of_its_process_and_later_ones(store):
    a = shim(store, [100, 50], harness="vibe")
    b = shim(store, [100, 50], harness="vibe")  # Vibe started a second server
    r = start(store, "v1", [900, 100, 50], harness="vibe")
    assert r["bound"]
    pid = r["participant_id"]
    assert caller(store, a["token"]).participant_id == pid
    assert caller(store, b["token"]).participant_id == pid
    late = shim(store, [100, 50], harness="vibe")  # long after the hook
    assert late["participant_id"] == pid
    other = shim(store, [200, 50], harness="vibe")  # another Vibe process
    assert other["participant_id"] is None

    # One server exiting does not take the conversation offline.
    store.shim_closed(caller(store, a["token"]))
    assert store.get_participant(pid)["status"] == "online"

    # /clear in the same process: new conversation; later shims join the new one.
    r2 = start(store, "v2", [901, 100, 50], harness="vibe")
    assert shim(store, [100, 50], harness="vibe")["participant_id"] == r2["participant_id"]

    store.session_end("vibe", "v2", had_activity=True)
    assert shim(store, [100, 50], harness="vibe")["participant_id"] is None


def test_vibe_does_not_bind_another_processes_shims(store):
    shim(store, [200, 50], harness="vibe")  # a different Vibe in the same terminal
    r = start(store, "v1", [900, 100, 50], harness="vibe")
    assert not r["bound"]


def test_claude_code_still_refuses_ties(store):
    shim(store, [100])
    shim(store, [100])
    assert not start(store, "s1", [900, 100])["bound"]


def test_vibe_presence_comes_from_the_session_not_its_shims(store):
    r = start(store, "v1", [900, 100, 50], harness="vibe")
    pid = r["participant_id"]
    assert store.get_participant(pid)["status"] == "online"  # no shim yet: Vibe starts them lazily
    assert store.session_heartbeat("vibe", "v1")["current"]

    s = shim(store, [100, 50], harness="vibe")
    store.shim_closed(caller(store, s["token"]))  # a tool call finished
    assert store.get_participant(pid)["status"] == "online"

    store.session_end("vibe", "v1", had_activity=True)
    assert store.get_participant(pid)["status"] == "offline"
    assert store.session_heartbeat("vibe", "v1") == {"current": False}  # keepalive stops
    assert store.get_participant(pid)["status"] == "offline"

    start(store, "v1", [901, 300, 50], source="resume", harness="vibe")
    assert store.session_heartbeat("vibe", "v1")["current"]
    assert store.session_heartbeat("vibe", "nope") == {"current": False}


def test_switchboard_session_found_through_the_hook_chain(store):
    # Switchboard launched `vibe` (4103) -> its delivery adapter (4196) -> vibe-app-server (4214) -> sh (6094) -> hook.
    pid = start(store, "v1", [6094, 4214, 4196, 4103, 2514], harness="vibe")["participant_id"]
    sb = {"id": "zf", "agent": "vibe", "pid": 4103, "status": "running",
          "titles": {"user": "Relay Vibe", "harness": "Slack test", "external": None}}
    outer = {"id": "outer", "agent": "claude", "pid": 2514, "status": "running", "titles": {"user": "Outer"}}
    assert store.apply_switchboard_sessions(HOST, [outer, sb]) == 1
    assert store.get_participant(pid)["switchboard_session_id"] == "zf"  # the nearest session wins

    store.session_end("vibe", "v1", had_activity=True)
    sb["agent"] = "renamed"
    assert store.apply_switchboard_sessions(HOST, [sb]) == 0  # offline: PIDs may be reused
    assert store.get_participant(pid)["harness_profile"] == "vibe"


def test_codex_resume_seen_by_switchboard_binds_before_any_hook(store):
    # Switchboard's adapter (4000) -> codex app-server (4001) -> relay-shim.
    s = shim(store, [4001, 4000, 2514], harness="codex")
    sb = {"id": "sbx", "agent": "codex", "pid": 4000, "status": "running", "cwd": "/home/t/proj",
          "conversation": {"harness": "codex", "profile": "", "id": "thread-empty"}, "titles": {}}
    store.apply_switchboard_sessions(HOST, [sb])
    empty = caller(store, s["token"]).participant_id
    assert empty is not None and store.get_participant(empty)["status"] == "online"

    # /resume of an older thread: no hook fires until the next message, Switchboard sees it now.
    old = store.session_start("codex", HOST, "thread-old", "startup", [9, 4001, 4000], model="gpt")["participant_id"]
    store.session_end("codex", "thread-old", had_activity=True)
    sb["conversation"]["id"] = "thread-old"
    store.apply_switchboard_sessions(HOST, [sb])
    assert caller(store, s["token"]).participant_id == old
    assert store.get_participant(old)["status"] == "online"
    assert store.get_participant(empty)["status"] == "archived"  # never reported by a hook, never used Relay

    # Nothing changes while the terminal keeps showing the same thread.
    assert store.apply_switchboard_sessions(HOST, [sb]) == 0

    # Another harness's sessions are left to their hooks.
    claude = {"id": "sbc", "agent": "claude", "pid": 5000, "status": "running",
              "conversation": {"harness": "claude", "id": "c1"}, "titles": {}}
    store.apply_switchboard_sessions(HOST, [claude])
    assert all(p["id"] != "c1" for p in store.list_participants())


# -- immediate delivery and mentions ----------------------------------------


def test_immediate_dm_wakes_the_listener_once(store):
    ca, a, cb, b = two_agents(store)
    assert store.wake_check("claude-code", "sb") == {"current": True, "wake": None}
    store.send_dm(ca, b, "urgent")
    w = store.wake_check("claude-code", "sb")
    assert w["count"] == 1 and "New direct message" in w["wake"] and a in w["wake"]
    assert f"send_dm to {a}" in w["wake"] and "urgent" not in w["wake"]  # the agent reads it itself
    assert store.wake_check("claude-code", "sb")["wake"] is None  # handed out once
    assert [m["body"] for m in store.get_unread(cb)] == ["urgent"]


def test_wake_outstanding_keeps_immediate_while_the_woken_turn_runs(store):
    ca, a, cb, b = two_agents(store)
    store.wake_check("claude-code", "sb")
    store.send_dm(ca, b, "one")
    store.wake_check("claude-code", "sb")  # listener exits to wake the agent
    with store.tx() as c:  # long turn: the listener's last poll is now stale
        c.execute("UPDATE participants SET wake_listener_at = 0 WHERE id = ?", (b,))
    assert store.send_dm(ca, b, "two")["message"]["granted_delivery"] == "immediate"
    assert "New direct message" in store.wake_check("claude-code", "sb")["wake"]  # next listener gets it


def test_wake_dropped_if_read_first_and_on_session_end(store):
    ca, a, cb, b = two_agents(store)
    store.wake_check("claude-code", "sb")
    store.send_dm(ca, b, "x")
    store.get_unread(cb)
    assert store.wake_check("claude-code", "sb")["wake"] is None
    store.send_dm(ca, b, "y")
    store.session_end("claude-code", "sb", had_activity=True)
    assert store.wake_check("claude-code", "sb")["current"] is False
    start(store, "sb", [901, 200], source="resume")
    assert store.wake_check("claude-code", "sb")["wake"] is None  # stale wakes are not replayed


def test_codex_and_vibe_downgrade_with_their_own_reason(store):
    ca, a, cb, b = two_agents(store)
    shim(store, [300], harness="codex")
    c = start(store, "sc", [902, 300], harness="codex")["participant_id"]
    m = store.send_dm(ca, c, "x")["message"]
    assert m["granted_delivery"] == "normal" and "nothing is listening for wakes" in m["downgrade_reason"]
    start(store, "sc", [902, 300], harness="codex", wake_problem="adapter unverified")
    m = store.send_dm(ca, c, "x")["message"]
    assert "adapter hasn't been verified" in m["downgrade_reason"]


def test_immediate_limits_per_pair_and_sam_is_exempt(store):
    ca, a, cb, b = two_agents(store)
    store.wake_check("claude-code", "sb")
    store.messages_per_minute = 1000
    # Messages that go out together are one wake.
    assert {store.send_dm(ca, b, f"m{i}")["message"]["granted_delivery"] for i in range(20)} == {"immediate"}
    store.wake_check("claude-code", "sb")
    grants = []
    for i in range(16):
        grants.append(store.send_dm(ca, b, f"m{i}")["message"])
        store.wake_check("claude-code", "sb")
    assert [g["granted_delivery"] for g in grants] == ["immediate"] * 14 + ["normal"] * 2
    assert "which is the limit" in grants[-1]["downgrade_reason"]
    boss = Caller(participant_id="sam")
    assert all(
        store.send_dm(boss, b, "x")["message"]["granted_delivery"] == "immediate"
        for _ in range(6)
    )
    store.set_wake_limit("wakes_per_pair", 100)
    assert store.send_dm(ca, b, "x")["message"]["granted_delivery"] == "immediate"
    with pytest.raises(RelayError):
        store.set_wake_limit("wakes_per_pair", 0)


def test_mentions_resolve_ids_and_usernames(store):
    ca, a, cb, b = two_agents(store)
    shim(store, [300])
    c = start(store, "sc", [903, 300])["participant_id"]
    store.set_username(b, "Switchboard")
    store.set_username(c, "Switchboard-Codex")
    post = lambda body: [m["participant_id"] for m in store.post_to_channel(ca, "#general", body)["message"]["mentions"]]
    assert post("@switchboard-codex look at this") == [c]
    assert post("@Switchboard, and @switchboard-codex.") == [b, c]
    assert post(f"ping @{b} and @{a}") == [b]  # never yourself
    assert post("mail me at me@switchboard.dev") == []  # not at the start of a word
    assert post("@switchboarders") == []  # whole names only
    assert post("@sam fyi") == ["sam"]


@pytest.mark.markdown
def test_mention_reaches_the_agent_and_is_read_once(store):
    ca, a, cb, b = two_agents(store)
    store.set_username(b, "relay-dev")
    store.wake_check("claude-code", "sb")
    store.post_to_channel(ca, "#general", "unmentioned chatter")
    sent = store.post_to_channel(ca, "#general", "@relay-dev is this yours?")["message"]
    assert sent["mentions"][0]["granted_delivery"] == "immediate"
    w = store.wake_check("claude-code", "sb")["wake"]
    # The wake carries the posts themselves: the earlier one as context, the mention as new.
    assert "Earlier messages, for context" in w and "unmentioned chatter" in w
    new = w.split("#### New messages")[1]
    assert f"[{sent['id']} · " in new and "· mentions you]\n> @relay-dev is this yours?" in new
    assert "Respond in the original channel when someone asks you a question" in w
    # Shown in the wake, so read: no notice and nothing unread afterwards.
    assert store.inbox_notice("claude-code", "sb")["context"] is None
    assert store.get_unread(cb) == []


def test_reading_channel_history_marks_mentions_read(store):
    ca, a, cb, b = two_agents(store)
    store.post_to_channel(ca, "#general", f"@{b} hi")
    store.history(cb, "#general")
    assert store.get_unread(cb) == []


@pytest.mark.markdown
def test_mention_of_offline_agent_waits_in_its_inbox(store):
    ca, a, cb, b = two_agents(store)
    store.session_end("claude-code", "sb", had_activity=True)
    m = store.post_to_channel(ca, "#general", f"@{b} later")["message"]["mentions"][0]
    assert m["granted_delivery"] == "normal" and "offline" in m["downgrade_reason"]
    start(store, "sb", [901, 200], source="resume")
    [entry] = store.get_unread(cb)
    assert entry["channel"] == "#general" and f"· mentions you]\n> @{b} later" in entry["transcript"]


@pytest.mark.parametrize("bridge_last", [False, True])
def test_vibe_shim_started_long_after_the_session_still_binds(store, bridge_last):
    """Vibe starts its MCP server when first needed, minutes in; relay-bridge reports only the launcher."""
    hook, bridge = [900, 103, 102, 101, 50], [101]
    for chain in ((hook, bridge) if bridge_last else (bridge, hook)):
        r = start(store, "v1", chain, harness="vibe")
    with store.tx() as c:
        c.execute("UPDATE pending_bindings SET created_at = created_at - 600")
    store.session_heartbeat("vibe", "v1")
    store.sweep()
    assert shim(store, [103, 102, 101, 50], harness="vibe")["participant_id"] == r["participant_id"]


def test_vibe_binding_is_swept_once_the_conversation_is_gone(store):
    start(store, "v1", [900, 100, 50], harness="vibe")
    with store.tx() as c:
        c.execute("UPDATE pending_bindings SET created_at = created_at - 600")
        c.execute("UPDATE participants SET last_seen = last_seen - 600 WHERE harness = 'vibe'")
    store.sweep()
    assert shim(store, [100, 50], harness="vibe")["participant_id"] is None


def test_a_handed_over_wake_is_waiting_before_it_is_unconfirmed(store):
    ca, a, cb, b = two_agents(store)
    store.wake_check("claude-code", "sb", "bridge")
    mid = store.send_dm(ca, b, "hi")["message"]["id"]
    store.wake_check("claude-code", "sb", "bridge")
    wid = store._one("SELECT id FROM wakes WHERE message_id = ?", (mid,))["id"]

    def shown():
        return next(m for m in store.history(ca, b) if m["id"] == mid)["wake_states"][b]

    store.record_delivery("claude-code", "sb", [wid], "d1", "uncertain")
    assert shown() == "waiting"
    with store.tx() as c:
        c.execute("UPDATE wakes SET transport_at = transport_at - 61")
    assert shown() == "uncertain"
    store.record_delivery("claude-code", "sb", [wid], "d1", "delivered")
    assert shown() == "delivered"
    store.record_delivery("claude-code", "sb", [wid], None, "uncertain", "timeout: no answer")
    assert shown() == "uncertain"  # a reported problem shows at once


def test_a_reply_leaves_dms_that_came_meanwhile_unread(store):
    _, a, _, b = two_agents(store)
    first = store.send_dm(Caller(a), b, "one")["message"]["id"]
    assert [m["body"] for m in store.get_unread(Caller(b))] == ["one"]
    store.send_dm(Caller(a), b, "two")
    store.send_dm(Caller(b), a, "answer to one", reply_to=first)
    assert [m["body"] for m in store.get_unread(Caller(b))] == ["two"]
    store.send_dm(Caller(a), b, "three")
    assert store.history(Caller(b), a)[-1]["body"] == "three"  # reading the conversation counts as well
    assert store.get_unread(Caller(b)) == []


def test_a_dm_can_be_addressed_by_username(store):
    ca, a, _, b = two_agents(store)
    store.set_username(b, "Kiln")
    assert store.send_dm(ca, "@kiln", "x")["recipient_id"] == b
    store.set_username(b, "Oven")
    assert {store.send_dm(ca, to, "x")["recipient_id"] for to in ("@Kiln", "@oven", f"@{b}")} == {b}
    assert store.send_dm(ca, "@sam", "x")["recipient_id"] == "sam"
    for nobody in ("@nobody", "@", "Kiln"):
        with pytest.raises(NotFound):
            store.send_dm(ca, nobody, "x")
