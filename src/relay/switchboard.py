"""Reads sessions from the local Switchboard daemon: profile, folder and conversation.

Switchboard is optional: if it is not running or not configured, Relay carries on
without it. The Relay server reads its own machine's daemon; every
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
import time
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


def subscriber_token() -> str | None:
    """RELAY_SWITCHBOARD_SUBSCRIBER_TOKEN, else bridge.subscriberToken from the local daemon's
    ~/.switchboard/host.json: a read-only token for its Bridge routes. Only ever sent to that
    local daemon."""
    if token := os.environ.get("RELAY_SWITCHBOARD_SUBSCRIBER_TOKEN"):
        return token
    try:
        bridge = json.loads((Path.home() / ".switchboard" / "host.json").read_text()).get("bridge") or {}
        return bridge.get("subscriberToken") or None
    except (OSError, ValueError, AttributeError):
        return None


async def interactive_bridge_sessions(http: httpx.AsyncClient) -> set[str] | None:
    """IDs of the local Switchboard's interactive Bridge sessions (managed task sessions are
    left out), or None if that can't be read."""
    url, token = configured_url(), subscriber_token()
    if not url or not token:
        return None
    try:
        r = await http.get(f"{url}/bridge/sessions", headers={"Authorization": f"Bearer {token}"}, timeout=5)
        r.raise_for_status()
        return {str(s.get("id")) for s in r.json() if isinstance(s, dict)}
    except (httpx.HTTPError, ValueError, TypeError):
        return None


def slim(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Only what Store.switchboard_inventory reads: profile, PIDs, the conversation each terminal
    shows and which attention request, nothing else Switchboard knows."""
    out = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        conv = s.get("conversation") if isinstance(s.get("conversation"), dict) else {}
        resume = s.get("resume") if isinstance(s.get("resume"), dict) else {}
        asked = s.get("attentionRequest") if isinstance(s.get("attentionRequest"), dict) else None
        out.append({
            "id": s.get("id"), "pid": s.get("pid"), "status": s.get("status", "running"),
            "agent": s.get("agent"), "cwd": s.get("cwd"), "createdAt": s.get("createdAt"),
            "exitCode": s.get("exitCode"), "idempotencyKey": s.get("idempotencyKey"),
            "resume": {"conversationId": resume.get("conversationId")} if resume.get("conversationId") else None,
            "conversation": {k: conv.get(k) for k in ("harness", "id", "profile")},
            "attentionRequest": {k: asked.get(k) for k in ("id", "dismissedAt")} if asked else None,
        })
    return out


WARN_AFTER = 60.0  # seconds: a restart of Switchboard is over long before that and is nobody's problem


class SwitchboardClient:
    def __init__(self, url: str, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self.http = httpx.AsyncClient(base_url=url, timeout=5, transport=transport)
        self.token = token
        self._failing_since: float | None = None  # the first failed read since the last good one
        self._warned = False
        self.attention_failed: set[tuple[str, str]] = set()  # said once each: it is tried again at every inventory

    async def sessions(self) -> list[dict[str, Any]] | None:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.get("/sessions", headers=headers)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            now = time.monotonic()
            if self._failing_since is None:
                self._failing_since = now
            if not self._warned and now - self._failing_since >= WARN_AFTER:
                log.warning("Switchboard not readable for %d s now (%s); using Relay's own names",
                            now - self._failing_since, e or type(e).__name__)
                self._warned = True
            return None
        if self._warned and self._failing_since is not None:
            log.info("Switchboard is readable again, after %d s", time.monotonic() - self._failing_since)
        self._failing_since, self._warned = None, False
        return data if isinstance(data, list) else data.get("sessions", [])

    async def launch(self, req: dict[str, Any]) -> dict[str, Any]:
        """Start one teammate for Relay: a new conversation, or a resume of its own."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        body: dict[str, Any] = {"agent": req["agent"], "cwd": req["cwd"], "idempotencyKey": req["launch_id"]}
        if req.get("conversation_id"):
            body["resume"] = {"conversationId": req["conversation_id"]}
        try:
            r = await self.http.post("/sessions", json=body, headers=headers, timeout=30)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            return {"ok": False, "error": f"Switchboard unreachable: {e}"}
        except httpx.HTTPError as e:  # it may have started all the same
            return {"ok": False, "uncertain": True, "error": f"Switchboard didn't answer: {e or type(e).__name__}"}
        if r.is_success:
            return {"ok": True, "session_id": r.json().get("id")}
        try:
            error = r.json().get("error") or r.json().get("message") or r.text
        except ValueError:
            error = r.text
        return {"ok": False, "error": f"Switchboard refused the launch: {error}"[:500]}

    async def prompt(self, req: dict[str, Any]) -> str | None:
        """Send a hire's first prompt, and return what went wrong, if anything. Its binding queues it until the
        harness can take it, and the key makes a repeat the same delivery."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.post(f"/sessions/{req['session_id']}/deliveries", headers=headers, timeout=15,
                                     json={"content": req["text"], "idempotencyKey": f"relay-first-{req['launch_id']}"})
        except httpx.HTTPError as e:
            return str(e) or type(e).__name__
        return None if r.is_success else f"{r.status_code} {r.text[:200]}"

    async def stop(self, session_id: str) -> bool:
        """Close one terminal (a teammate's). Its conversation stays resumable."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.delete(f"/sessions/{session_id}", headers=headers, timeout=15)
            return r.is_success or r.status_code == 404
        except httpx.HTTPError:
            return False

    async def attention(self, session_id: str, request: dict[str, Any] | None) -> str | None:
        """Show an agent's request for the operator's attention at its terminal, or clear it. Returns what went wrong, if anything."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        path = f"/sessions/{session_id}/attention-request"
        try:
            r = await (self.http.put(path, json=request, headers=headers) if request else self.http.delete(path, headers=headers))
        except httpx.HTTPError as e:
            return str(e) or type(e).__name__
        return None if r.is_success else f"{r.status_code} {r.text[:200]}"

    async def close(self) -> None:
        await self.http.aclose()


async def carry_out(sb: SwitchboardClient, result: dict[str, Any], report) -> None:
    """Teammate launches and stops, and attention requests to show, that Relay asked this host for. `report(launch_id, outcome)` sends
    a launch's result back to Relay."""
    for req in result.get("launches", []):
        log.info("starting a teammate for Relay (%s)", req["launch_id"])
        outcome = await sb.launch(req)
        if not outcome["ok"]:
            log.warning("teammate launch %s failed: %s", req["launch_id"], outcome["error"])
        await report(req["launch_id"], outcome)
    for req in result.get("prompts", []):  # again at the next inventory until it has joined
        if problem := await sb.prompt(req):
            log.warning("first prompt of teammate launch %s not sent: %s", req["launch_id"], problem)
    for req in result.get("stops", []):
        log.info("stopping teammate %s for Relay", req["member_id"])
        await sb.stop(req["session_id"])
    for req in result.get("attention", []):  # again at the next inventory until it shows
        key = (req["session_id"], (req["request"] or {}).get("id", ""))
        if (problem := await sb.attention(req["session_id"], req["request"])) and key not in sb.attention_failed:
            sb.attention_failed.add(key)
            log.warning("attention request of session %s not %s in Switchboard: %s", req["session_id"],
                        "shown" if req["request"] else "cleared", problem)


async def sync_forever(relay_url: str, interval: float = 10.0) -> None:
    """Push this machine's Switchboard sessions to the Relay service at `relay_url`."""
    from . import procs
    from .outage import Outage

    url = configured_url()
    if not url:
        raise SystemExit("RELAY_SWITCHBOARD_URL is empty: nothing to sync")
    sb = SwitchboardClient(url, configured_token())
    host = procs.hostname()
    relay = httpx.AsyncClient(base_url=relay_url, timeout=10)
    warned = False
    outage = Outage(log)
    log.info("syncing Switchboard %s on %s to %s", url, host, relay_url)
    try:
        while True:
            sessions = await sb.sessions()
            if sessions is not None:
                try:
                    r = await relay.post("/v1/switchboard/sessions", json={"host": host, "sessions": slim(sessions)})
                    r.raise_for_status()
                    warned = False
                    outage.answered()
                    async def report(launch_id: str, outcome: dict[str, Any]) -> None:
                        await relay.post(f"/v1/switchboard/launches/{launch_id}", json=outcome)
                    await carry_out(sb, r.json(), report)
                except httpx.HTTPError as e:
                    if not outage.failed(e) and not warned:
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
