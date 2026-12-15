"""Harness lifecycle hook: reports session start and end to the Relay service.

Reads the harness's hook JSON on stdin. Always exits 0 and prints nothing, so a
missing or broken Relay never disturbs the harness.

    relay-hook --harness claude-code
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import httpx

from . import config, procs


def report(harness: str, payload: dict) -> None:
    event = payload.get("hook_event_name", "")
    session_id = payload.get("session_id")
    if not session_id:
        return
    url = config.service_url()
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
    if event in ("SessionStart", "session_start"):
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
        }
        r = httpx.post(f"{url}/v1/sessions/start", json=body, timeout=3)
        procs.debug_log("hook", response=r.status_code, body=r.text[:300])
    elif event in ("SessionEnd", "session_end"):
        body = {
            "harness": harness,
            "session_id": session_id,
            "reason": payload.get("reason", ""),
            "had_activity": had_activity(payload),
        }
        r = httpx.post(f"{url}/v1/sessions/end", json=body, timeout=3)
        procs.debug_log("hook", reason=body["reason"], had_activity=body["had_activity"], body=r.text[:300])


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
    args = parser.parse_args()
    try:
        report(args.harness, json.load(sys.stdin))
    except Exception as e:  # never break the harness
        print(f"relay-hook: {e}", file=sys.stderr)
    sys.exit(0)
