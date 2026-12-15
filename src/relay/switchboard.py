"""Reads session titles from the local Switchboard daemon.

Switchboard is optional: if it is not running or not configured, Relay carries on
with its own fallback names. Only this machine's daemon is read for now; sessions
are matched to Relay participants on the harness PID (see Store.apply_switchboard_sessions).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("relay.switchboard")


def configured_url() -> str | None:
    """RELAY_SWITCHBOARD_URL; empty disables. Default: the local daemon."""
    url = os.environ.get("RELAY_SWITCHBOARD_URL", "http://127.0.0.1:7777")
    return url.rstrip("/") or None


def configured_token() -> str | None:
    """RELAY_SWITCHBOARD_TOKEN, else the local daemon's own token from ~/.switchboard/host.json.
    The token is only ever sent to that local daemon."""
    if token := os.environ.get("RELAY_SWITCHBOARD_TOKEN"):
        return token
    try:
        return json.loads((Path.home() / ".switchboard" / "host.json").read_text()).get("token")
    except (OSError, ValueError):
        return None


class SwitchboardClient:
    def __init__(self, url: str, token: str | None):
        self.http = httpx.AsyncClient(base_url=url, timeout=5)
        self.token = token
        self._warned = False

    async def sessions(self) -> list[dict[str, Any]] | None:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.get("/sessions", headers=headers)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            if not self._warned:
                log.warning("Switchboard not readable (%s); using Relay's own names", e)
                self._warned = True
            return None
        self._warned = False
        return data if isinstance(data, list) else data.get("sessions", [])

    async def close(self) -> None:
        await self.http.aclose()
