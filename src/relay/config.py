"""Runtime settings, from environment variables."""

from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo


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


# Switchboard tasks are not Relay participants. Switchboard sets these only for a session
# launched with a task binding (its MCP server for receive_followup/report_result) and for
# its delivery-check runs; never for an operator terminal, whose follow-up delivery uses
# SWITCHBOARD_DELIVERY_TOKEN instead. See README "Switchboard tasks".
TASK_ENV = ("SWITCHBOARD_MCP_TOKEN", "SWITCHBOARD_MCP_BINDING")


# Revision of Relay's agent tools. The session-start hook and the Pi extension report it, so
# Relay knows the harness loaded its tools from code that has them: a harness keeps the tool
# list it loaded at startup. This number only gates features: sessions with at least revision 2
# have set_my_name and get_my_identity (identity.py). Vibe's plugins/vibe/mcp.json carries its
# own RELAY_TOOLS_REVISION, raised whenever the tools change so Vibe lists them again; it is
# deliberately not this number.
TOOLS_REVISION = 2


def in_switchboard_task() -> bool:
    return any(os.environ.get(name) for name in TASK_ENV)


def db_path() -> Path:
    default = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "relay" / "relay.db"
    return Path(os.environ.get("RELAY_DB", default))


def local_timezone() -> str:
    """This machine's zone as an IANA name (RELAY_TIMEZONE overrides), until one is set in Relay's settings."""
    name = os.environ.get("RELAY_TIMEZONE", "").strip()
    if not name and "zoneinfo/" in (link := os.path.realpath("/etc/localtime")):
        name = link.split("zoneinfo/", 1)[1]
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return "UTC"
    return name


def text_format() -> str:
    """How data is laid out in what agents read: json, or markdown (the earlier format, kept to compare)."""
    return "markdown" if os.environ.get("RELAY_TEXT_FORMAT", "").strip().lower() == "markdown" else "json"


def bind_host() -> str:
    return os.environ.get("RELAY_BIND", "127.0.0.1")


def port() -> int:
    return int(os.environ.get("RELAY_PORT", "7788"))


PRESENCE_TIMEOUT = float(os.environ.get("RELAY_PRESENCE_TIMEOUT", "45"))
HEARTBEAT_INTERVAL = PRESENCE_TIMEOUT / 3
