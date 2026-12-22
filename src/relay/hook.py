"""Harness hook: reports session start and end to Relay, and shows new messages.

Reads the harness's hook JSON on stdin and always exits 0, so a missing or
broken Relay never disturbs the harness. On session start and at pauses
(a prompt submitted, a tool finished) it prints a one-line notice of new unread
Relay messages in the harness's context format, and nothing otherwise.

    relay-hook --harness claude-code [--delivery immediate]
    relay-hook --harness claude-code --listen   # immediate delivery (Claude Code asyncRewake)

Runs after every tool call, so it sticks to the standard library on that path.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request

from . import config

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


def report(harness: str, payload: dict, delivery: list[str]) -> str | None:
    """Tell Relay about the event; return context to show the agent, if any."""
    event = payload.get("hook_event_name", "")
    session_id = payload.get("session_id")
    if not session_id:
        return None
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
        if harness in SWITCHBOARD_WAKE_HARNESSES and os.environ.get("SWITCHBOARD_DELIVERY_TOKEN"):
            start_switchboard_listener(harness, session_id)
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
# Harnesses only Switchboard can start a turn in: inside a Switchboard terminal with
# follow-up delivery, a detached listener hands Relay's wakes to the local Switchboard.
SWITCHBOARD_WAKE_HARNESSES = {"vibe": ("vibe",), "codex": ("codex",)}


def harness_process(harness: str) -> int | None:
    """The harness process this hook runs under, found by name."""
    import psutil

    prefixes = KEEPALIVE_HARNESSES.get(harness) or SWITCHBOARD_WAKE_HARNESSES.get(harness, ())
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


def start_switchboard_listener(harness: str, session_id: str) -> None:
    """Leave a detached listener that wakes this conversation through Switchboard."""
    from . import procs

    pid = harness_process(harness)
    procs.debug_log("hook", switchboard_listener_for=pid, session_id=session_id,
                    switchboard_session=os.environ.get("SWITCHBOARD_SESSION_ID"))
    if pid is None:
        return
    subprocess.Popen(
        [sys.executable, "-m", "relay.hook", "--harness", harness, "--listen-switchboard", session_id,
         "--watch-pid", str(pid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,  # the inherited environment carries the Switchboard session and token
    )


def deliver_to_switchboard(wake: str) -> dict:
    """Queue Relay's prompt as a follow-up turn in this Switchboard terminal."""
    import uuid

    origin = os.environ["SWITCHBOARD_DELIVERY_ORIGIN"].rstrip("/")
    session = os.environ["SWITCHBOARD_SESSION_ID"]
    req = urllib.request.Request(
        f"{origin}/sessions/{session}/deliveries",
        data=json.dumps({"content": wake, "mode": "immediate", "idempotencyKey": f"relay-{uuid.uuid4()}"}).encode(),
        headers={"content-type": "application/json",
                 "authorization": "Bearer " + os.environ["SWITCHBOARD_DELIVERY_TOKEN"]},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read() or b"{}")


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


def claude_print_mode() -> bool:
    """Whether the Claude Code running this hook is a one-shot `claude -p` / `--print` run."""
    import psutil

    try:
        pid = int(os.environ.get("CLAUDE_PID") or 0) or os.getppid()
        args = psutil.Process(pid).cmdline()
    except (ValueError, psutil.Error):
        return False
    return any(a in ("-p", "--print") for a in args[1:])


def listen(harness: str, payload: dict) -> int:
    """Immediate-delivery listener, run as a Claude Code `asyncRewake` hook on SessionStart
    and Stop. Long-polls Relay and, when an immediate DM or mention arrives, exits 2 with
    the Relay prompt on stderr, which wakes the conversation with it (or queues it behind
    the current turn). The next Stop starts a new listener. One per conversation: a
    second one exits at once.
    """
    session_id = payload.get("session_id")
    if not session_id or payload.get("agent_id"):  # subagents share the parent's conversation
        return 0
    if claude_print_mode():  # `claude -p` waits for async hooks, so a listener would hold it open forever
        return 0
    if payload.get("hook_event_name") == "Stop":
        turn_end(harness, session_id)  # before listening, so what waited during the turn comes now

    def wake(text: str) -> bool:
        print(text, file=sys.stderr)
        return True  # stop: exiting is what wakes Claude Code

    # Watch Claude Code itself: the hook runs under a shell that outlives it when it dies.
    claude = int(os.environ.get("CLAUDE_PID") or 0)
    parent = os.getppid()
    alive = (lambda: _pid_alive(claude)) if claude else (lambda: os.getppid() == parent)
    return 2 if _locked_listen(harness, session_id, wake, alive) else 0


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def listen_switchboard(harness: str, session_id: str, watch_pid: int) -> None:
    """Detached listener for a harness in a Switchboard terminal: each wake becomes a
    Switchboard follow-up delivery, and listening goes on until the harness exits or
    Relay ends the conversation."""

    def wake(text: str) -> bool:
        from . import procs

        try:
            receipt = deliver_to_switchboard(text)
            procs.debug_log("hook", session_id=session_id, switchboard_delivery=receipt.get("state"),
                            reason=receipt.get("reason"))
        except Exception as e:  # the message is still unread in Relay; the notice covers it
            procs.debug_log("hook", session_id=session_id, switchboard_delivery_error=str(e))
        return False

    _locked_listen(harness, session_id, wake, lambda: _pid_alive(watch_pid))


def _locked_listen(harness: str, session_id: str, wake, alive) -> bool:
    """Run one listener per conversation (a lock file); True if it ended by waking."""
    import fcntl
    from pathlib import Path

    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "relay"
    state.mkdir(parents=True, exist_ok=True)
    lock_path = state / f"listen-{harness}-{session_id}.lock"
    lock = open(lock_path, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    try:
        return _listen(harness, session_id, wake, alive)
    finally:
        # Relay hands each wake out once, so a rare second listener racing this unlink is harmless.
        lock_path.unlink(missing_ok=True)


def _listen(harness: str, session_id: str, wake, alive) -> bool:
    started = time.monotonic()
    seen_current = False
    while alive():
        try:
            result = post("/v1/sessions/wait", {"harness": harness, "session_id": session_id, "timeout": 25}, 35)
        except Exception:
            time.sleep(5)  # Relay restarting or unreachable
            continue
        if result.get("wake"):
            if os.environ.get("RELAY_DEBUG"):
                from . import procs

                procs.debug_log("hook", session_id=session_id, wake=result.get("count"))
            if wake(result["wake"]):
                return True
            seen_current = True
        elif result.get("current"):
            seen_current = True
        elif seen_current or time.monotonic() - started > 20:
            return False  # the session ended (the start hook runs beside this one, so allow it time)
        else:
            time.sleep(1)
    return False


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
    """The hook output that puts `context` in front of the agent."""
    if harness in ("claude-code", "codex"):
        return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})
    if harness == "vibe":
        # system_message is the line the user sees; additional_context goes to the model only.
        return json.dumps({"system_message": context.split(" (")[0] + ".",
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
                        help="an extra delivery mode this plugin supports, e.g. immediate (repeatable)")
    parser.add_argument("--listen", action="store_true", help="wait for immediate messages (asyncRewake hook)")
    parser.add_argument("--keepalive", metavar="SESSION_ID", help=argparse.SUPPRESS)
    parser.add_argument("--listen-switchboard", metavar="SESSION_ID", help=argparse.SUPPRESS)
    parser.add_argument("--watch-pid", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    from .config import in_switchboard_task

    if in_switchboard_task():  # tasks are not participants: no identity, notices or listeners
        sys.exit(0)
    if args.keepalive:
        keepalive(args.harness, args.keepalive, args.watch_pid)
        return
    if args.listen_switchboard:
        listen_switchboard(args.harness, args.listen_switchboard, args.watch_pid)
        return
    if args.listen:
        try:
            code = listen(args.harness, json.load(sys.stdin))
        except Exception as e:
            print(f"relay-hook: {e}", file=sys.stderr)
            code = 0
        sys.exit(code)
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
