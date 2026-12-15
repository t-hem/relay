"""Runtime settings, from environment variables."""

from __future__ import annotations

import os
from pathlib import Path


def service_url() -> str:
    """Where shims and hooks reach the Relay service."""
    return os.environ.get("RELAY_URL", "http://127.0.0.1:7788").rstrip("/")


def db_path() -> Path:
    default = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "relay" / "relay.db"
    return Path(os.environ.get("RELAY_DB", default))


def bind_host() -> str:
    return os.environ.get("RELAY_BIND", "127.0.0.1")


def port() -> int:
    return int(os.environ.get("RELAY_PORT", "7788"))


PRESENCE_TIMEOUT = float(os.environ.get("RELAY_PRESENCE_TIMEOUT", "45"))
HEARTBEAT_INTERVAL = PRESENCE_TIMEOUT / 3
