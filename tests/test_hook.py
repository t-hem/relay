from relay.hook import had_activity


def test_had_activity_reads_transcript(tmp_path):
    t = tmp_path / "s.jsonl"
    assert had_activity({}) is None
    assert had_activity({"transcript_path": str(t)}) is False  # never written
    t.write_text("")
    assert had_activity({"transcript_path": str(t)}) is False
    t.write_text('{"type": "user"}\n')
    assert had_activity({"transcript_path": str(t)}) is True


def test_render_for_claude_code():
    import json

    from relay.hook import render

    out = json.loads(render("claude-code", "PostToolUse", "Relay: 1 unread"))
    assert out == {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "Relay: 1 unread"}}


def test_had_activity_reads_vibe_session_folder(tmp_path):
    import json

    folder = tmp_path / "unified" / "abc"
    payload = {"hook_event_name": "session_end", "transcript_path": str(folder)}
    assert had_activity(payload) is False  # Vibe never saved it
    folder.mkdir(parents=True)
    assert had_activity(payload) is None  # saved, but no summary yet
    summary = {"entry": {"session": {"preview": None, "tokenUsage": {"totalTokens": 0}}}}
    (folder / "listing-summary.json").write_text(json.dumps(summary))
    assert had_activity(payload) is None
    summary["entry"]["session"]["preview"] = "fix the parser"
    (folder / "listing-summary.json").write_text(json.dumps(summary))
    assert had_activity(payload) is True


def test_render_for_vibe():
    import json

    from relay.hook import render

    out = json.loads(render("vibe", "post_tool", "Relay: 1 unread message (1 from X). Call get_unread_messages."))
    assert out["hook_specific_output"]["additional_context"].startswith("Relay: 1 unread")
    assert out["system_message"] == "Relay: 1 unread message."


def test_keepalive_stops_when_the_harness_is_gone(monkeypatch):
    import subprocess

    from relay import hook

    calls = []
    monkeypatch.setattr(hook, "post", lambda *a, **k: calls.append(a) or {"current": True})
    dead = subprocess.Popen(["true"])
    dead.wait()
    hook.keepalive("vibe", "v1", dead.pid)  # returns at once instead of looping
    assert calls == []


def test_keepalive_stops_when_relay_says_the_session_ended(monkeypatch):
    import os

    from relay import hook

    monkeypatch.setattr(hook, "post", lambda *a, **k: {"current": False})
    hook.keepalive("vibe", "v1", os.getpid())


def test_listener_wakes_once_and_cleans_up(monkeypatch, tmp_path, capsys):
    from relay import hook

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    replies = iter([{"current": True, "wake": None}, {"current": True, "wake": "Relay: wake up", "count": 1}])
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: next(replies))
    assert hook.listen("claude-code", {"session_id": "s1", "hook_event_name": "Stop"}) == 2
    assert capsys.readouterr().err.strip() == "Relay: wake up"
    assert not list((tmp_path / "relay").glob("listen-*"))  # lock removed


def test_listener_skips_subagents_and_stops_when_the_session_ends(monkeypatch, tmp_path):
    from relay import hook

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: {"current": False, "wake": None})
    assert hook.listen("claude-code", {"session_id": "s1", "agent_id": "sub"}) == 0
    calls = iter([{"current": True, "wake": None}, {"current": False, "wake": None}])
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: next(calls))
    assert hook.listen("claude-code", {"session_id": "s1"}) == 0
