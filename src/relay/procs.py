"""Process ancestry, used to join a harness's hook and its MCP shim."""

from __future__ import annotations

import os
import socket

import psutil


def ancestors(depth: int = 6) -> list[int]:
    """PIDs of this process's ancestors, nearest first (excluding this process)."""
    out: list[int] = []
    try:
        proc = psutil.Process(os.getpid()).parent()
        while proc is not None and len(out) < depth:
            out.append(proc.pid)
            proc = proc.parent()
    except psutil.Error:
        pass
    return out


def hostname() -> str:
    return socket.gethostname()
