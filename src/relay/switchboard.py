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
    """Only what Store.apply_switchboard_sessions reads: titles, PIDs and the
    conversation each terminal shows, nothing else Switchboard knows."""
    out = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        conv = s.get("conversation") if isinstance(s.get("conversation"), dict) else {}
        titles = s.get("titles") if isinstance(s.get("titles"), dict) else {}
        resume = s.get("resume") if isinstance(s.get("resume"), dict) else {}
        out.append({
            "id": s.get("id"), "pid": s.get("pid"), "status": s.get("status", "running"),
            "agent": s.get("agent"), "cwd": s.get("cwd"), "createdAt": s.get("createdAt"),
            "exitCode": s.get("exitCode"), "idempotencyKey": s.get("idempotencyKey"),
            "resume": {"conversationId": resume.get("conversationId")} if resume.get("conversationId") else None,
            "customTitle": s.get("customTitle"), "title": s.get("title"),
            "titles": {k: titles.get(k) for k in ("user", "external", "harness")},
            "conversation": {k: conv.get(k) for k in ("harness", "id", "profile")},
        })
    return out


def slim_entry(e: dict[str, Any]) -> dict[str, Any]:
    """Only what Store.reconcile_persistence reads from a persistence entry."""
    return {k: e.get(k) for k in ("conversationId", "harness", "agent", "cwd", "label", "state", "detail", "sessionId")}


class SwitchboardClient:
    def __init__(self, url: str, token: str | None, transport: httpx.AsyncBaseTransport | None = None):
        self.http = httpx.AsyncClient(base_url=url, timeout=5, transport=transport)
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

    async def restore(self, req: dict[str, Any]) -> dict[str, Any]:
        """Launch one Keep active restore; the result Relay's restore_result takes."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        body = {"agent": req["agent"], "cwd": req["cwd"], "label": req.get("label") or None,
                "resume": {"conversationId": req["conversation_id"]}, "idempotencyKey": req["restore_id"]}
        try:
            r = await self.http.post("/sessions", json=body, headers=headers, timeout=30)
        except httpx.HTTPError as e:
            return {"ok": False, "error": f"Switchboard unreachable: {e}"}
        if r.is_success:
            session = r.json()
            if not session.get("resume"):
                # A Switchboard from before the resume field ignores it and starts a fresh
                # conversation, which would only leave a stray identity behind. Close it.
                try:
                    await self.http.delete(f"/sessions/{session.get('id')}", headers=headers)
                except httpx.HTTPError:
                    pass
                return {"ok": False, "status": 426,
                        "error": "this host's Switchboard cannot resume conversations yet; update and restart it"}
            return {"ok": True, "session_id": session.get("id")}
        try:
            error = r.json().get("error") or r.json().get("message") or r.text
        except ValueError:
            error = r.text
        return {"ok": False, "status": r.status_code, "error": f"Switchboard refused the launch: {error}"[:500]}

    async def launch(self, req: dict[str, Any]) -> dict[str, Any]:
        """Start one teammate for Relay: a new conversation, or a resume of its own."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        body: dict[str, Any] = {"agent": req["agent"], "cwd": req["cwd"], "idempotencyKey": req["launch_id"]}
        if req.get("conversation_id"):
            body["resume"] = {"conversationId": req["conversation_id"]}
        try:
            r = await self.http.post("/sessions", json=body, headers=headers, timeout=30)
        except httpx.HTTPError as e:
            return {"ok": False, "error": f"Switchboard unreachable: {e}"}
        if r.is_success:
            return {"ok": True, "session_id": r.json().get("id")}
        try:
            error = r.json().get("error") or r.json().get("message") or r.text
        except ValueError:
            error = r.text
        return {"ok": False, "error": f"Switchboard refused the launch: {error}"[:500]}

    async def persistence(self) -> list[dict[str, Any]] | None:
        """The daemon's own persistence list, or None if it has none (an older Switchboard) or
        can't be read right now. None never hands a host over or back."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.get("/bridge/persistence", headers=headers)
            if not r.is_success:
                return None
            data = r.json()
        except (httpx.HTTPError, ValueError):
            return None
        data = data if isinstance(data, list) else data.get("entries") if isinstance(data, dict) else None
        return [slim_entry(e) for e in data if isinstance(e, dict)] if isinstance(data, list) else None

    async def persist(self, entry: dict[str, Any]) -> bool:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        body = {k: entry[k] for k in ("harness", "agent", "cwd", "label") if entry.get(k) is not None}
        try:
            r = await self.http.put(f"/bridge/persistence/{entry['conversationId']}", json=body, headers=headers)
            return r.is_success
        except httpx.HTTPError:
            return False

    async def unpersist(self, conversation_id: str) -> bool:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.delete(f"/bridge/persistence/{conversation_id}", headers=headers)
            return r.is_success or r.status_code == 404
        except httpx.HTTPError:
            return False

    async def stop(self, session_id: str) -> bool:
        """Close one terminal (a teammate's). Its conversation stays resumable."""
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            r = await self.http.delete(f"/sessions/{session_id}", headers=headers, timeout=15)
            return r.is_success or r.status_code == 404
        except httpx.HTTPError:
            return False

    async def close(self) -> None:
        await self.http.aclose()


async def carry_out(sb: SwitchboardClient, result: dict[str, Any], report) -> None:
    """Teammate launches and stops Relay asked this host for (the restores are handled by the
    caller). `report(launch_id, outcome)` sends a launch's result back to Relay."""
    for req in result.get("launches", []):
        log.info("starting a teammate for Relay (%s)", req["launch_id"])
        outcome = await sb.launch(req)
        if not outcome["ok"]:
            log.warning("teammate launch %s failed: %s", req["launch_id"], outcome["error"])
        await report(req["launch_id"], outcome)
    for req in result.get("stops", []):
        log.info("stopping teammate %s for Relay", req["member_id"])
        await sb.stop(req["session_id"])
    for entry in result.get("persist_put", []):  # retried next round until the list shows it
        if not await sb.persist(entry):
            log.warning("Switchboard didn't take Keep active for %s", entry["participant_id"])
    for entry in result.get("persist_delete", []):
        if not await sb.unpersist(entry["conversationId"]):
            log.warning("Switchboard didn't drop Keep active for %s", entry["participant_id"])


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
                    r = await relay.post("/v1/switchboard/sessions", json={
                        "host": host, "sessions": slim(sessions), "persistence": await sb.persistence()})
                    r.raise_for_status()
                    warned = False
                    for req in r.json().get("restores", []):
                        log.info("restoring %s (%s) for Relay", req["participant_id"], req["conversation_id"])
                        result = await sb.restore(req)
                        if not result["ok"]:
                            log.warning("restore of %s failed: %s", req["participant_id"], result["error"])
                        await relay.post(f"/v1/switchboard/restores/{req['restore_id']}", json=result)

                    async def report(launch_id: str, outcome: dict[str, Any]) -> None:
                        await relay.post(f"/v1/switchboard/launches/{launch_id}", json=outcome)
                    await carry_out(sb, r.json(), report)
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
