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


def test_switchboard_listener_delivers_each_wake_and_keeps_listening(monkeypatch, tmp_path):
    import os

    from relay import hook

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    replies = iter([
        {"current": True, "wake": "Relay: one", "count": 1},
        {"current": True, "wake": None},
        {"current": True, "wake": "Relay: two", "count": 1},
        {"current": False, "wake": None},
    ])
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: next(replies))
    sent = []
    monkeypatch.setattr(hook, "deliver_to_switchboard", lambda text: sent.append(text) or {"state": "queued"})
    hook.listen_switchboard("codex", "thread-1", os.getpid())
    assert sent == ["Relay: one", "Relay: two"]


def test_switchboard_listener_starts_only_in_a_switchboard_terminal(monkeypatch):
    from relay import hook

    started = []
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: {})
    monkeypatch.setattr(hook, "start_switchboard_listener", lambda h, s: started.append((h, s)))
    monkeypatch.setattr("relay.procs.ancestors", lambda harness: [1])
    payload = {"hook_event_name": "SessionStart", "session_id": "t1"}
    monkeypatch.delenv("SWITCHBOARD_DELIVERY_TOKEN", raising=False)
    hook.report("codex", payload, [])
    assert started == []
    monkeypatch.setenv("SWITCHBOARD_DELIVERY_TOKEN", "tok")
    hook.report("codex", payload, [])
    hook.report("claude-code", payload, [])
    assert started == [("codex", "t1")]


def test_service_url_from_env_then_machine_file(monkeypatch, tmp_path):
    from relay import config

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("RELAY_URL", raising=False)
    assert config.service_url() == "http://127.0.0.1:7788"
    (tmp_path / "relay").mkdir()
    (tmp_path / "relay" / "url").write_text("https://relay.example.ts.net:8446/\n")
    assert config.service_url() == "https://relay.example.ts.net:8446"
    monkeypatch.setenv("RELAY_URL", "http://other:1")
    assert config.service_url() == "http://other:1"


def test_listener_stays_out_of_claude_print_runs(monkeypatch, tmp_path):
    import subprocess
    import sys

    from relay import hook

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setattr(hook, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("polled Relay")))
    fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "-p", "hi"])
    try:
        monkeypatch.setenv("CLAUDE_PID", str(fake.pid))
        assert hook.claude_print_mode()
        assert hook.listen("claude-code", {"session_id": "s1", "hook_event_name": "SessionStart"}) == 0
    finally:
        fake.kill()
    monkeypatch.setenv("CLAUDE_PID", str(__import__("os").getpid()))
    assert not hook.claude_print_mode()


def test_listener_stops_when_claude_dies_even_if_its_shell_lives(monkeypatch, tmp_path):
    import subprocess
    import sys

    from relay import hook

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    fake = subprocess.Popen([sys.executable, "-c", "pass"])
    fake.wait()
    monkeypatch.setenv("CLAUDE_PID", str(fake.pid))  # already gone
    monkeypatch.setattr(hook, "post", lambda *a, **k: {"current": True, "wake": None})
    assert hook.listen("claude-code", {"session_id": "s1", "hook_event_name": "Stop"}) == 0


def test_switchboard_tasks_are_ignored(monkeypatch, capsys):
    import io
    import sys

    import pytest

    from relay import config, hook

    monkeypatch.setattr(hook, "post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("contacted Relay")))
    for name in config.TASK_ENV:
        monkeypatch.delenv("SWITCHBOARD_MCP_TOKEN", raising=False)
        monkeypatch.delenv("SWITCHBOARD_MCP_BINDING", raising=False)
        monkeypatch.setenv(name, "x")
        assert config.in_switchboard_task()
        monkeypatch.setattr(sys, "argv", ["relay-hook", "--harness", "codex"])
        monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name": "SessionStart", "session_id": "t1"}'))
        with pytest.raises(SystemExit) as e:
            hook.main()
        assert e.value.code == 0
    assert capsys.readouterr().out == ""
    monkeypatch.delenv("SWITCHBOARD_MCP_TOKEN", raising=False)
    monkeypatch.delenv("SWITCHBOARD_MCP_BINDING", raising=False)
    monkeypatch.setenv("SWITCHBOARD_DELIVERY_TOKEN", "operator terminal")
    assert not config.in_switchboard_task()


def test_vibe_reports_the_tools_of_the_plugin_snapshot_it_loaded(monkeypatch, tmp_path):
    import json

    from relay import config, hook

    def snapshot(env):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        (d / "mcp.json").write_text(json.dumps({"mcpServers": {"relay": {"command": "relay-shim", "env": env}}}))
        return str(d)

    monkeypatch.setenv("PLUGIN_ROOT", snapshot({"RELAY_DEBUG": "1"}))  # a conversation from before the tools
    assert hook.loaded_tools_revision("vibe") == 0
    monkeypatch.setenv("PLUGIN_ROOT", snapshot({"RELAY_TOOLS_REVISION": "4"}))
    assert hook.loaded_tools_revision("vibe") == config.TOOLS_REVISION
    monkeypatch.setenv("PLUGIN_ROOT", str(tmp_path / "missing"))
    assert hook.loaded_tools_revision("vibe") == 0
    assert hook.loaded_tools_revision("claude-code") == config.TOOLS_REVISION  # reads the live server
    monkeypatch.delenv("PLUGIN_ROOT")
    assert hook.loaded_tools_revision("vibe") == config.TOOLS_REVISION
