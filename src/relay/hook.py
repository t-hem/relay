"""Harness hook: reports session start and end to Relay, and shows new messages.

Reads the harness's hook JSON on stdin and always exits 0, so a missing or
broken Relay never disturbs the harness. On session start and at pauses
(a prompt submitted, a tool finished) it prints any Relay messages for the
agent in the harness's context format, and nothing otherwise.

    relay-hook --harness claude-code [--delivery active]

Runs after every tool call, so it sticks to the standard library on that path.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

from . import config

START_EVENTS = ("SessionStart", "session_start")
END_EVENTS = ("SessionEnd", "session_end")
PAUSE_EVENTS = ("UserPromptSubmit", "PostToolUse")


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
            ancestors=procs.ancestors(),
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
            "ancestors": procs.ancestors(),
            "cwd": payload.get("cwd") or os.getcwd(),
            "model": model,
            "parent_session_id": payload.get("parent_session_id"),
            "profile": profile(),
            "delivery_modes": delivery,
        }
        procs.debug_log("hook", response=post("/v1/sessions/start", body, timeout=3))
        return inbox(harness, session_id)
    if event in END_EVENTS:
        from . import procs

        body = {
            "harness": harness,
            "session_id": session_id,
            "reason": payload.get("reason", ""),
            "had_activity": had_activity(payload),
        }
        procs.debug_log("hook", reason=body["reason"], had_activity=body["had_activity"],
                        response=post("/v1/sessions/end", body, timeout=3))
        return None
    if event in PAUSE_EVENTS:
        return inbox(harness, session_id)
    return None


def inbox(harness: str, session_id: str) -> str | None:
    result = post("/v1/sessions/inbox", {"harness": harness, "session_id": session_id}, timeout=1.5)
    if result.get("context") and os.environ.get("RELAY_DEBUG"):
        from . import procs

        procs.debug_log("hook", session_id=session_id, shown_active=result.get("active"),
                        noticed_passive=result.get("passive"))
    return result.get("context")


def render(harness: str, event: str, context: str) -> str:
    """The hook output that puts `context` in front of the agent."""
    if harness == "claude-code":
        return json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}})
    return context


def profile() -> str:
    """Which account of the harness this is: Claude Code's config folder, if not the default."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").rstrip("/")
    if not config_dir:
        return ""
    return os.path.basename(config_dir).lstrip(".")


def had_activity(payload: dict) -> bool | None:
    """Whether anything happened in the harness conversation, or None if we can't tell.

    Claude Code writes a conversation's transcript only once something is said in
    it, so a session opened just to /resume another has no transcript file.
    """
    path = payload.get("transcript_path")
    if not path:
        return None
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--harness", required=True)
    parser.add_argument("--delivery", action="append", default=[],
                        help="a proactive mode this plugin delivers, e.g. active (repeatable)")
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        context = report(args.harness, payload, args.delivery)
        if context:
            print(render(args.harness, payload.get("hook_event_name", ""), context))
    except Exception as e:  # never break the harness
        print(f"relay-hook: {e}", file=sys.stderr)
    sys.exit(0)
