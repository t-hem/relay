"""Reads session titles from the local Switchboard daemon.

Switchboard is optional: if it is not running or not configured, Relay carries on
with its own fallback names. The Relay server reads its own machine's daemon; every
other machine runs `relay-switchboard-sync`, which reads that machine's daemon with
its local token and pushes the sessions to Relay, so no host token leaves its machine.
Sessions are matched to Relay participants on host and harness PID (see
Store.apply_switchboard_sessions).
"""

from __future__ import annotations

import asyncio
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


def slim(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only what Store.apply_switchboard_sessions reads: titles, PIDs and the
    conversation each terminal shows, nothing else Switchboard knows."""
    out = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        conv = s.get("conversation") if isinstance(s.get("conversation"), dict) else {}
        titles = s.get("titles") if isinstance(s.get("titles"), dict) else {}
        out.append({
            "id": s.get("id"), "pid": s.get("pid"), "status": s.get("status", "running"),
            "agent": s.get("agent"), "cwd": s.get("cwd"),
            "customTitle": s.get("customTitle"), "title": s.get("title"),
            "titles": {k: titles.get(k) for k in ("user", "external", "harness")},
            "conversation": {k: conv.get(k) for k in ("harness", "id", "profile")},
        })
    return out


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


async def sync_forever(relay_url: str, interval: float = 10.0) -> None:
    """Push this machine's Switchboard sessions to the Relay service at `relay_url`."""
    from . import procs

    url = configured_url()
    if not url:
        raise SystemExit("RELAY_SWITCHBOARD_URL is empty: nothing to sync")
    sb = SwitchboardClient(url, configured_token())
    host = procs.hostname()
    relay = httpx.AsyncClient(base_url=relay_url, timeout=10)
    warned = False
    log.info("syncing Switchboard %s on %s to %s", url, host, relay_url)
    try:
        while True:
            sessions = await sb.sessions()
            if sessions is not None:
                try:
                    r = await relay.post("/v1/switchboard/sessions", json={"host": host, "sessions": slim(sessions)})
                    r.raise_for_status()
                    warned = False
                except httpx.HTTPError as e:
                    if not warned:
                        log.warning("Relay not reachable at %s (%s)", relay_url, e)
                        warned = True
            await asyncio.sleep(interval)
    finally:
        await sb.close()
        await relay.aclose()


def sync_main() -> None:
    """relay-switchboard-sync: run on each machine with Switchboard but not the Relay server."""
    from . import config

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # not a line per request every 10s
    try:
        asyncio.run(sync_forever(config.service_url()))
    except KeyboardInterrupt:
        pass
