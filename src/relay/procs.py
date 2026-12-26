"""Process ancestry, used to join a harness's hook and its MCP shim."""

from __future__ import annotations

import os
import socket

import psutil


def ancestors(harness: str, depth: int = 6) -> list[int]:
    """PIDs of this process's ancestors, nearest first (excluding this process).

    When the harness names its own PID in the environment (Claude Code sets
    CLAUDE_PID for its children), that PID goes first, so hook and shim match on
    it exactly however many wrappers sit in between. Only Claude Code's own hooks
    may use it: another harness started from a Claude Code shell inherits it.
    """
    out: list[int] = []
    harness_pid = os.environ.get("CLAUDE_PID", "") if harness == "claude-code" else ""
    if harness_pid.isdigit():
        out.append(int(harness_pid))
    try:
        proc = psutil.Process(os.getpid()).parent()
        while proc is not None and len(out) < depth:
            if proc.pid not in out:
                out.append(proc.pid)
            proc = proc.parent()
    except psutil.Error:
        pass
    return out


def cwd(pid: int) -> str | None:
    """The folder a process is in now, or None if that can't be told (it ended, or the folder is gone)."""
    try:
        folder = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        return None
    return None if folder.endswith(" (deleted)") else folder


def hostname() -> str:
    return socket.gethostname()


def debug_log(component: str, **fields: object) -> None:
    """Append one line to ~/.local/state/relay/<component>.log when RELAY_DEBUG is set."""
    if not os.environ.get("RELAY_DEBUG"):
        return
    import json
    import time
    from pathlib import Path

    d = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "relay"
    d.mkdir(parents=True, exist_ok=True)
    line = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "pid": os.getpid(), **fields}
    with open(d / f"{component}.log", "a") as f:
        f.write(json.dumps(line, default=str) + "\n")
