"""Runtime settings, from environment variables."""

from __future__ import annotations

import os
from pathlib import Path


DEFAULT_URL = "http://127.0.0.1:7788"


def url_file() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "relay" / "url"


def service_url() -> str:
    """Where shims and hooks reach the Relay service: RELAY_URL, else the machine's
    ~/.config/relay/url (one line; how machines other than the server's find it, whatever
    harness or launcher started the agent), else this machine."""
    url = os.environ.get("RELAY_URL", "").strip()
    if not url:
        try:
            url = url_file().read_text().strip().splitlines()[0].strip()
        except (OSError, IndexError):
            url = ""
    return (url or DEFAULT_URL).rstrip("/")


def db_path() -> Path:
    default = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "relay" / "relay.db"
    return Path(os.environ.get("RELAY_DB", default))


def bind_host() -> str:
    return os.environ.get("RELAY_BIND", "127.0.0.1")


def port() -> int:
    return int(os.environ.get("RELAY_PORT", "7788"))


PRESENCE_TIMEOUT = float(os.environ.get("RELAY_PRESENCE_TIMEOUT", "45"))
HEARTBEAT_INTERVAL = PRESENCE_TIMEOUT / 3
