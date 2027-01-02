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

    out = json.loads(render("vibe", "post_tool", "## Relay context\n\nYou are @a\n\nYou have 1 post in #general by @b waiting. Read it."))
    assert out["hook_specific_output"]["additional_context"].startswith("## Relay context")
    assert out["system_message"] == "Relay: 1 post in #general by @b"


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


def test_retired_listener_flags_exit_quietly():
    """Sessions that loaded the old hooks still run these; exit 2 would wake the agent with stderr."""
    import subprocess
    import sys

    for args in (["--listen"], ["--listen-switchboard", "x"]):
        out = subprocess.run([sys.executable, "-m", "relay.hook", "--harness", "claude-code", *args],
                             input="{}", capture_output=True, text=True, timeout=30)
        assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


def test_hook_stands_down_in_a_bridged_session(monkeypatch):
    """relay-bridge serves a bridged Claude session, so its hook does nothing there. Vibe's still
    reports the session (that binds its shims) and shows the notice (its adapter can't)."""
    from relay import hook

    calls = []
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: calls.append(path) or {})
    monkeypatch.setattr(hook, "inbox", lambda harness, sid, turn=False, start=False: f"notice {harness}")
    monkeypatch.setattr(hook, "start_keepalive", lambda harness, sid: None)
    monkeypatch.setenv("HARNESS_BRIDGE_SOCKET", "/run/x.sock")
    for event in ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SessionEnd"):
        assert hook.report("claude-code", {"hook_event_name": event, "session_id": "s"}, []) is None
    assert calls == []
    assert hook.report("vibe", {"hook_event_name": "session_start", "session_id": "s"}, []) == "notice vibe"
    assert hook.report("vibe", {"hook_event_name": "post_tool", "session_id": "s"}, []) == "notice vibe"
    assert calls == ["/v1/sessions/start"]


def test_final_question():
    from relay.hook import final_question

    for text in ("Merge it?", "Done.\n\nWant me to\nmerge it?", "**Merge it?**", "He asked \u201cmerge?\u201d", "(or later?)\n"):
        assert final_question(text), text
    for text in (None, "", "  ", "Merged.", "Merge it?\n\nI'll wait.", "Merge it? I'll wait.", ["?"]):
        assert final_question(text) is None, text
    assert final_question("Done.\n\nMerge\nit?") == "Merge it?"


def test_a_question_at_the_end_of_a_turn_continues_it(monkeypatch, capsys):
    import io
    import json
    import sys

    import pytest

    from relay import config, hook

    calls, answer = [], {"reminder": "call request_attention"}
    monkeypatch.setattr(hook, "post", lambda path, body, timeout: calls.append((path, body)) or answer)
    for name in config.TASK_ENV:
        monkeypatch.delenv(name, raising=False)

    def stop(harness="claude-code", message="Secret plan. Merge it?", **more):
        calls.clear()
        monkeypatch.setattr(sys, "argv", ["relay-hook", "--harness", harness])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(
            {"hook_event_name": "Stop", "session_id": "s", "last_assistant_message": message, **more})))
        with pytest.raises(SystemExit) as e:
            hook.main()
        assert e.value.code == 0
        out = capsys.readouterr().out
        return [path for path, _ in calls], json.loads(out) if out else None

    block = {"decision": "block", "reason": "call request_attention"}
    for socket in (None, "/run/x.sock"):  # with and without a binding
        monkeypatch.setenv("HARNESS_BRIDGE_SOCKET", socket) if socket else monkeypatch.delenv("HARNESS_BRIDGE_SOCKET", raising=False)
        assert stop() == (["/v1/sessions/question"], block)
        assert "Secret" not in json.dumps(calls)
        assert stop(message="Merged.") == ([] if socket else ["/v1/sessions/turn"], None)
        assert stop(agent_id="sub") == ([], None)
    monkeypatch.delenv("HARNESS_BRIDGE_SOCKET")
    assert stop("codex") == (["/v1/sessions/turn"], None)
    answer = {"reminder": None}
    assert stop() == (["/v1/sessions/question", "/v1/sessions/turn"], None)
    monkeypatch.setattr(hook, "post", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert stop() == ([], None)
