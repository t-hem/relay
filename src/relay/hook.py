"""Harness hook: reports session start and end to Relay, and shows new messages.

A fallback for sessions relay-bridge can't fully serve. In a session with a Harness Bridge
binding (HARNESS_BRIDGE_SOCKET set) relay-bridge reports the session and delivers wakes, so
this hook stands down where the adapter can also show Relay's unread notice
(BRIDGE_NOTICE_HARNESSES). Codex and Vibe keep it running: it shows the notice, and Vibe's
report names the process that starts its MCP shims, which binds them. Without a binding (a
terminal outside Switchboard, an eval run) it does the whole job, except waking the agent.

Reads the harness's hook JSON on stdin and always exits 0, so a missing or
broken Relay never disturbs the harness. On session start and at pauses
(a prompt submitted, a tool finished) it prints a one-line notice of new unread
Relay messages in the harness's context format, and nothing otherwise.

In Claude Code, with or without a binding, it also looks at how a turn ends. If that is a question,
Relay may have the agent continue with a reminder to call request_attention (attention.py).

    relay-hook --harness codex

Runs after every tool call, so it sticks to the standard library on that path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

from . import config

# Harnesses whose Bridge adapter injects context, so relay-bridge shows the unread notice.
BRIDGE_NOTICE_HARNESSES = ("claude-code", "pi")

START_EVENTS = ("SessionStart", "session_start")
END_EVENTS = ("SessionEnd", "session_end")
# Claude Code: UserPromptSubmit, PostToolUse. Vibe: pre_agent, post_tool.
PAUSE_EVENTS = ("UserPromptSubmit", "PostToolUse", "pre_agent", "post_tool")
# A prompt was submitted: a real turn, when an unnamed agent is asked to choose a username.
TURN_EVENTS = ("UserPromptSubmit", "pre_agent")
# The agent finished its turn (Claude Code and Codex: Stop; Vibe: post_agent). Relay holds
# wakes while a turn is under way and sends what gathered as one prompt after it.
TURN_END_EVENTS = ("Stop", "post_agent")


def post(path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        config.service_url() + path,
        data=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def bridged() -> bool:
    """relay-bridge serves this session: it has a Harness Bridge binding."""
    return bool(os.environ.get("HARNESS_BRIDGE_SOCKET"))


def report(harness: str, payload: dict, delivery: list[str]) -> str | None:
    """Tell Relay about the event; return context to show the agent, if any."""
    event = payload.get("hook_event_name", "")
    session_id = payload.get("session_id")
    if not session_id:
        return None
    if event == "Stop" and harness in QUESTION_HARNESSES and not payload.get("agent_id"):
        if reminder := question_reminder(harness, session_id, payload.get("last_assistant_message")):
            return reminder  # the turn goes on: Relay holds wakes until the next Stop reports its end
    if bridged() and harness in BRIDGE_NOTICE_HARNESSES:
        return None  # relay-bridge does the rest
    if event in START_EVENTS:
        from . import procs  # psutil: only needed here

        procs.debug_log(
            "hook",
            harness=harness,
            event=event,
            session_id=session_id,
            source=payload.get("source"),
            model=payload.get("model"),
            claude_pid=os.environ.get("CLAUDE_PID"),
            ancestors=procs.ancestors(harness),
            payload_keys=sorted(payload),
        )
        model = payload.get("model") or ""
        if isinstance(model, dict):  # some harnesses send {"id": ..., "display_name": ...}
            model = model.get("display_name") or model.get("id") or ""
        body = {
            "harness": harness,
            "host": procs.hostname(),
            "session_id": session_id,
            "source": payload.get("source", "startup"),
            "ancestors": procs.ancestors(harness),
            "cwd": payload.get("cwd") or os.getcwd(),
            "model": model,
            "parent_session_id": payload.get("parent_session_id"),
            "profile": profile(harness),
            "delivery_modes": delivery,
            "tools_revision": loaded_tools_revision(harness),
        }
        procs.debug_log("hook", response=post("/v1/sessions/start", body, timeout=3))
        if harness in KEEPALIVE_HARNESSES:
            start_keepalive(harness, session_id)
        return inbox(harness, session_id, start=True)
    if event in END_EVENTS:
        from . import procs

        body = {
            "harness": harness,
            "session_id": session_id,
            "reason": payload.get("reason", ""),
            "had_activity": had_activity(payload),
        }
        procs.debug_log("hook", reason=body["reason"], had_activity=body["had_activity"],
                        transcript_path=payload.get("transcript_path"),
                        response=post("/v1/sessions/end", body, timeout=3))
        return None
    if event in TURN_END_EVENTS:
        if not payload.get("agent_id"):  # not a subagent's
            turn_end(harness, session_id)
        return None
    if event in PAUSE_EVENTS:
        turn = event in TURN_EVENTS and not payload.get("agent_id")  # not a subagent's
        return inbox(harness, session_id, turn=turn)
    return None


# Harnesses whose MCP servers run only during a tool call, so nothing else shows
# that the conversation is open (Relay's HOOK_PRESENCE_HARNESSES).
KEEPALIVE_HARNESSES = {"vibe": ("vibe",)}  # harness -> process name prefixes


def harness_process(harness: str) -> int | None:
    """The harness process this hook runs under, found by name."""
    import psutil

    prefixes = KEEPALIVE_HARNESSES.get(harness, ())
    try:
        proc = psutil.Process(os.getpid()).parent()
        for _ in range(6):
            if proc is None:
                return None
            if proc.name().startswith(prefixes):
                return proc.pid
            proc = proc.parent()
    except psutil.Error:
        pass
    return None


def start_keepalive(harness: str, session_id: str) -> None:
    """Leave a detached process that keeps the conversation online while it is open."""
    from . import procs

    pid = harness_process(harness)
    procs.debug_log("hook", keepalive_for=pid, session_id=session_id)
    if pid is None:
        return
    subprocess.Popen(
        [sys.executable, "-m", "relay.hook", "--harness", harness, "--keepalive", session_id, "--watch-pid", str(pid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,  # outlives the hook and the harness's process group signals
    )


def keepalive(harness: str, session_id: str, watch_pid: int) -> None:
    """Heartbeat until the harness process exits or Relay says the session is over."""
    interval = config.PRESENCE_TIMEOUT / 3
    while True:
        try:
            os.kill(watch_pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        try:
            if not post("/v1/sessions/heartbeat", {"harness": harness, "session_id": session_id}, timeout=3).get(
                "current", True
            ):
                return
        except Exception:
            pass  # Relay restarting or unreachable: keep trying
        time.sleep(interval)


def loaded_tools_revision(harness: str) -> int:
    """The tools revision the harness actually loaded, which may be older than this code.

    Vibe pins a snapshot of each plugin to a conversation when it is created and keeps it
    across resumes, and caches tool lists by the snapshot's MCP config, so a resumed Vibe
    conversation can run today's hook with an old tool list. Its hooks get PLUGIN_ROOT, the
    snapshot it loaded; RELAY_TOOLS_REVISION in that mcp.json says which tools it has (2 and
    up have set_my_name). Other harnesses read the tool list from the running MCP server.
    """
    root = os.environ.get("PLUGIN_ROOT")
    if harness != "vibe" or not root:
        return config.TOOLS_REVISION
    try:
        with open(os.path.join(root, "mcp.json")) as f:
            servers = json.load(f).get("mcpServers", {})
        revision = int(servers.get("relay", {}).get("env", {}).get("RELAY_TOOLS_REVISION", 0))
    except (OSError, ValueError, AttributeError):
        return 0
    return config.TOOLS_REVISION if revision >= 2 else 0


# Harnesses whose Stop hook gets the agent's last message and can have it continue.
QUESTION_HARNESSES = ("claude-code",)


def final_question(message: object) -> str | None:
    """The last paragraph of a message if it ends with a question mark, bar closing quotes, brackets and emphasis."""
    if not isinstance(message, str) or not message.strip():
        return None
    last = re.split(r"\n\s*\n", message.strip())[-1]
    return " ".join(last.split()) if last.rstrip("*_`\"'”’») \n").endswith("?") else None


def question_reminder(harness: str, session_id: str, message: object) -> str | None:
    """What Relay has to say about a turn that ends on a question. It gets only a hash: the text stays here."""
    question = final_question(message)
    if question is None:
        return None
    body = {"harness": harness, "session_id": session_id, "question": hashlib.sha256(question.encode("utf-8", "replace")).hexdigest()}
    try:
        return post("/v1/sessions/question", body, timeout=1.5).get("reminder")
    except Exception:  # Relay unreachable, or older than this: the turn just ends
        return None


def turn_end(harness: str, session_id: str) -> None:
    try:
        post("/v1/sessions/turn", {"harness": harness, "session_id": session_id, "state": "end"}, timeout=1.5)
    except Exception:  # Relay unreachable: it stops holding on its own after TURN_HOLD
        pass


def inbox(harness: str, session_id: str, turn: bool = False, start: bool = False) -> str | None:
    body = {"harness": harness, "session_id": session_id, "turn": turn, "start": start}
    result = post("/v1/sessions/inbox", body, timeout=1.5)
    if result.get("context") and os.environ.get("RELAY_DEBUG"):
        from . import procs

        procs.debug_log("hook", session_id=session_id, new=result.get("new"), unread=result.get("unread"))
    return result.get("context")


def render(harness: str, event: str, context: str) -> str:
    """The hook output that puts `context` in front of the agent. At the end of a turn, that continues the turn."""
    if event == "Stop" and harness in QUESTION_HARNESSES:
        return json.dumps({"decision": "block", "reason": context})
    if harness in ("claude-code", "codex"):
        return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})
    if harness == "vibe":
        # system_message is the line the user sees; additional_context goes to the model only.
        waiting = re.search(r"^You have (.+?) waiting\.", context, re.M)
        about = waiting.group(1) if waiting else "current activity" if "\nYour current activity in Relay " in context else context.rsplit("\n## ", 1)[-1].removeprefix("## ").split("\n")[0].lower()
        return json.dumps({"system_message": f"Relay: {about}",
                           "hook_specific_output": {"additional_context": context}})
    return context


def profile(harness: str = "claude-code") -> str:
    """Which account of the harness this is: its config folder, if not the default."""
    var = {"claude-code": "CLAUDE_CONFIG_DIR", "vibe": "VIBE_HOME", "codex": "CODEX_HOME"}.get(harness, "")
    config_dir = os.environ.get(var, "").rstrip("/") if var else ""
    if not config_dir:
        return ""
    return os.path.basename(config_dir).lstrip(".")


def had_activity(payload: dict) -> bool | None:
    """Whether anything happened in the harness conversation, or None if we can't tell.

    Claude Code writes a conversation's transcript only once something is said in
    it, so a session opened just to /resume another has no transcript file. Vibe
    gives a session folder, saved only once something is said in it; its
    listing-summary.json carries the first prompt and token usage.
    """
    path = payload.get("transcript_path")
    if not path:
        return None
    if os.path.isdir(path) or payload.get("hook_event_name") == "session_end":
        return _vibe_session_activity(path)
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _vibe_session_activity(folder: str) -> bool | None:
    if not os.path.exists(folder):
        return False
    try:
        with open(os.path.join(folder, "listing-summary.json")) as f:
            session = json.load(f)["entry"]["session"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if session.get("preview") or (session.get("tokenUsage") or {}).get("totalTokens"):
        return True
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--harness", required=True)
    parser.add_argument("--delivery", action="append", default=[],
                        help="retired: no current plugin passes it, but sessions with older hooks may")
    # Retired listeners: sessions that loaded Relay's old hooks still run these until they restart.
    # Exit 0 quietly; an asyncRewake hook that exits 2 (argparse's error code) wakes its agent.
    parser.add_argument("--listen", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--listen-switchboard", metavar="SESSION_ID", help=argparse.SUPPRESS)
    parser.add_argument("--keepalive", metavar="SESSION_ID", help=argparse.SUPPRESS)
    parser.add_argument("--watch-pid", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    from .config import in_switchboard_task

    if in_switchboard_task():  # tasks are not participants: no identity, notices or listeners
        sys.exit(0)
    if args.listen or args.listen_switchboard:
        sys.exit(0)
    if args.keepalive:
        keepalive(args.harness, args.keepalive, args.watch_pid)
        return
    try:
        payload = json.load(sys.stdin)
        context = report(args.harness, payload, args.delivery)
        if context:
            print(render(args.harness, payload.get("hook_event_name", ""), context))
    except Exception as e:  # never break the harness
        print(f"relay-hook: {e}", file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
