"""Keep active: bring marked agents back in the same conversation whenever their terminal is gone.

Relay decides; each host's Switchboard launches. A host is only ever asked in the reply
to its own Switchboard inventory (the server's poller, or that host's
relay-switchboard-sync), so a host that is off or unreachable is never sent anything: it
shows as "waiting for host" until it reports again. Per agent, attempts back off and stop
at a cap ("needs attention"); per host, at most one launch goes out per LAUNCH_SPACING,
which staggers launches after a reboot.

With Keep active on, every exit is restored (/exit, a closed terminal, a crash, a
reboot). Turning it off is the only way to keep the agent down; the setting lives in the
database, so it takes effect at the next inventory without a restart.
"""

from __future__ import annotations

import secrets
import time
from typing import Any

# Relay harness name -> the harness name Switchboard reports in Session.conversation.
SB_HARNESS = {"claude-code": "claude", "codex": "codex", "vibe": "vibe", "pi": "pi"}

HOST_STALE = 40.0        # no inventory for this long: the host is treated as offline
LAUNCH_SPACING = 10.0    # per host, at most one restore launch this often
PENDING_TIMEOUT = 90.0   # a handed-out request with no result and no terminal counts as failed
START_TIMEOUT = 150.0    # a resumed terminal that never reports its conversation needs attention
STABLE_AFTER = 300.0     # running this long resets the attempt count
MAX_ATTEMPTS = 6
BACKOFF_BASE, BACKOFF_CAP = 30.0, 900.0

STATE_LABELS = {
    "pending": "restoring soon",
    "running": "running",
    "restoring": "restoring",
    "starting": "starting",
    "retrying": "retrying",
    "waiting_host": "waiting for host",
    "needs_attention": "needs attention",
}


def _now() -> float:
    return time.time()


def backoff(attempts: int) -> float:
    return min(BACKOFF_BASE * 2 ** max(attempts - 1, 0), BACKOFF_CAP)


class RestoreMixin:
    """Store methods for Keep active. Mixed into Store, which supplies tx/_one/_all/_emit."""

    # -- operator controls ----------------------------------------------------

    def set_keep_active(self, participant_id: str, enabled: bool) -> dict[str, Any]:
        from .store import NotFound, RelayError

        now = _now()
        with self.tx() as c:
            p = c.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
            if p is None:
                raise NotFound(f"no participant {participant_id!r}")
            if not enabled:
                row = c.execute("SELECT host FROM keep_active WHERE participant_id = ?", (participant_id,)).fetchone()
                remove = row is not None and self.host_persistence(c, row["host"]) == "switchboard"
                c.execute(
                    "UPDATE keep_active SET enabled = 0, state = 'pending', restore_id = NULL, detail = NULL,"
                    " sb_pending = ?, updated_at = ? WHERE participant_id = ?",
                    ("remove" if remove else None, now, participant_id),
                )
            else:
                target = self._restore_target(c, p)
                c.execute(
                    "INSERT INTO keep_active (participant_id, enabled, host, sb_agent, harness, conversation_id, cwd,"
                    " label, state, attempts, next_attempt_at, updated_at)"
                    " VALUES (:pid, 1, :host, :agent, :harness, :conv, :cwd, :label, 'pending', 0, 0, :now)"
                    " ON CONFLICT(participant_id) DO UPDATE SET enabled = 1, host = :host, sb_agent = :agent,"
                    " harness = :harness, conversation_id = :conv, cwd = :cwd, label = :label, state = 'pending',"
                    " attempts = 0, next_attempt_at = 0, restore_id = NULL, detail = NULL, updated_at = :now",
                    {"pid": participant_id, "now": now, **target},
                )
                if self.host_persistence(c, target["host"]) == "switchboard":
                    c.execute("UPDATE keep_active SET sb_pending = 'add' WHERE participant_id = ?", (participant_id,))
        self._emit("participants", {})
        return self.get_participant(participant_id)

    def retry_restore(self, participant_id: str) -> dict[str, Any]:
        """Manual retry after "needs attention": attempts start over at once."""
        from .store import NotFound

        with self.tx() as c:
            p = c.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
            row = c.execute("SELECT * FROM keep_active WHERE participant_id = ? AND enabled = 1", (participant_id,)).fetchone()
            if p is None or row is None:
                raise NotFound(f"{participant_id!r} is not kept active")
            target = self._restore_target(c, p, fallback=row)
            c.execute(
                "UPDATE keep_active SET host = :host, sb_agent = :agent, harness = :harness, conversation_id = :conv,"
                " cwd = :cwd, label = :label, state = 'pending', attempts = 0, next_attempt_at = 0,"
                " restore_id = NULL, detail = NULL, updated_at = :now WHERE participant_id = :pid",
                {"pid": participant_id, "now": _now(), **target},
            )
        self._emit("participants", {})
        return self.get_participant(participant_id)

    def _restore_target(self, c: Any, p: Any, fallback: Any = None) -> dict[str, str]:
        """What to resume: the agent's latest conversation, in the Switchboard agent and
        folder it last ran in. Only agents seen in a Switchboard terminal qualify."""
        from .store import RelayError

        if p["kind"] != "agent":
            raise RelayError("only agents can be kept active")
        harness = SB_HARNESS.get(p["harness"])
        if harness is None:
            raise RelayError(f"{p['harness'] or 'this harness'} agents cannot be restored")
        hs = c.execute(
            "SELECT session_id, cwd FROM harness_sessions WHERE participant_id = ? ORDER BY created_at DESC LIMIT 1",
            (p["id"],),
        ).fetchone()
        agent = p["sb_agent"] or (fallback["sb_agent"] if fallback else None)
        if not agent or hs is None or not p["host"]:
            raise RelayError("only agents seen in a Switchboard terminal can be kept active")
        # The terminal's launch folder first: a hook's cwd follows the shell (it can be
        # any subfolder), but the harness files the conversation under the launch folder.
        cwd = p["sb_cwd"] or (fallback["cwd"] if fallback else "") or hs["cwd"]
        if not cwd:
            raise RelayError("the agent's folder is not known")
        return {"host": p["host"], "agent": agent, "harness": harness, "conv": hs["session_id"], "cwd": cwd,
                "label": self.display_name(p)}

    # -- reading ----------------------------------------------------------------

    def _keep_active_rows(self) -> dict[str, Any]:
        return {r["participant_id"]: r for r in self._all("SELECT * FROM keep_active WHERE enabled = 1")}

    def _host_seen(self) -> dict[str, float]:
        return {r["host"]: r["last_inventory_at"] for r in self._all("SELECT * FROM switchboard_hosts")}

    def _host_owner(self) -> dict[str, str]:
        return {r["host"]: r["persistence"] for r in self._all("SELECT host, persistence FROM switchboard_hosts")}

    def _describe_keep_active(self, row: Any, hosts: dict[str, float], now: float) -> dict[str, Any] | None:
        if row is None:
            return None
        seen = hosts.get(row["host"])
        state, detail = row["state"], row["detail"]
        host_online = seen is not None and now - seen <= HOST_STALE
        if not host_online and state != "needs_attention":
            state = "waiting_host"
            detail = f"no Switchboard report from {row['host']}" + (" yet" if seen is None else " lately")
        elif state == "retrying" and row["next_attempt_at"] > now:
            detail = f"{detail + '; ' if detail else ''}next try in {int(row['next_attempt_at'] - now)}s"
        owner = self._host_owner().get(row["host"], "relay")
        if owner == "switchboard" and row["sb_pending"] == "add" and host_online:
            state, detail = "pending", "handing over to the host's Switchboard"
        return {
            "enabled": True,
            "state": state,
            "label": STATE_LABELS.get(state, state),
            "detail": detail,
            "host": row["host"],
            "host_online": host_online,
            "attempts": row["attempts"],
            "conversation_id": row["conversation_id"],
            "kept_by": "Switchboard" if owner == "switchboard" else "Relay",
        }

    # -- reconciling against a host's inventory ---------------------------------

    def reconcile_restores(self, host: str, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Record that `host` reported, update its kept-active agents from its inventory,
        and return the restore launches it should make now (at most one)."""
        now = _now()
        running = [s for s in sessions if s.get("status", "running") == "running"]
        by_conv = {((s.get("conversation") or {}).get("harness"), (s.get("conversation") or {}).get("id")): s
                   for s in running if (s.get("conversation") or {}).get("id")}
        by_resume = {(s.get("resume") or {}).get("conversationId"): s for s in running if (s.get("resume") or {}).get("conversationId")}
        exited = {s.get("idempotencyKey"): s for s in sessions if s.get("status") == "exited" and s.get("idempotencyKey")}
        self._running_ids = {s.get("id") for s in running}
        requests: list[dict[str, Any]] = []
        changed = False
        with self.tx() as c:
            h = c.execute("SELECT * FROM switchboard_hosts WHERE host = ?", (host,)).fetchone()
            last_launch = h["last_launch_at"] if h and h["last_launch_at"] else 0.0
            c.execute(
                "INSERT INTO switchboard_hosts (host, last_inventory_at) VALUES (?, ?)"
                " ON CONFLICT(host) DO UPDATE SET last_inventory_at = excluded.last_inventory_at",
                (host, now),
            )
            owned = c.execute("SELECT persistence FROM switchboard_hosts WHERE host = ?", (host,)).fetchone()
            kept = [] if owned and owned["persistence"] == "switchboard" else \
                c.execute("SELECT * FROM keep_active WHERE enabled = 1 AND host = ?", (host,)).fetchall()
            for t in kept:  # none once the host's Switchboard keeps them itself
                p = c.execute("SELECT * FROM participants WHERE id = ?", (t["participant_id"],)).fetchone()
                upd = self._next_restore_step(t, p, by_conv, by_resume, exited, now, last_launch, bool(requests))
                if upd.pop("_launch", False):
                    requests.append({
                        "restore_id": upd["restore_id"], "participant_id": t["participant_id"], "agent": t["sb_agent"],
                        "harness": t["harness"], "conversation_id": t["conversation_id"], "cwd": upd.get("cwd", t["cwd"]),
                        "label": t["label"],
                    })
                    c.execute("UPDATE switchboard_hosts SET last_launch_at = ? WHERE host = ?", (now, host))
                if any(upd.get(k, t[k]) != t[k] for k in upd):
                    sets = ", ".join(f"{k} = ?" for k in upd)
                    c.execute(f"UPDATE keep_active SET {sets}, updated_at = ? WHERE participant_id = ?",
                              (*upd.values(), now, t["participant_id"]))
                    changed = True
        if changed:
            self._emit("participants", {})
        return requests

    def _next_restore_step(self, t: Any, p: Any, by_conv: dict, by_resume: dict, exited: dict, now: float,
                           last_launch: float, launched: bool) -> dict[str, Any]:
        """The changes to one kept-active row given its host's inventory. `_launch` asks
        for a restore request to be handed to the host."""
        base: dict[str, Any] = {}
        if p is not None and p["sb_cwd"] and p["sb_cwd"] != t["cwd"]:
            base["cwd"] = p["sb_cwd"]  # follow the folder its terminal was launched in
        return {**base, **self._restore_step(t, p, by_conv, by_resume, exited, now, last_launch, launched)}

    def _restore_step(self, t: Any, p: Any, by_conv: dict, by_resume: dict, exited: dict, now: float,
                      last_launch: float, launched: bool) -> dict[str, Any]:
        live = by_conv.get((t["harness"], t["conversation_id"]))
        if live is not None:
            since = t["running_since"] or now
            upd: dict[str, Any] = {"state": "running", "detail": None, "restore_id": None, "running_since": since,
                                   "sb_session_id": live.get("id")}
            if live.get("cwd"):
                upd["cwd"] = live["cwd"]
            if now - since >= STABLE_AFTER:
                upd["attempts"] = 0
            return upd
        starting = by_resume.get(t["conversation_id"])
        if starting is not None:
            opened = (starting.get("conversation") or {}).get("id")
            if opened and opened != t["conversation_id"]:
                return {"state": "needs_attention", "detail": f"the terminal opened conversation {opened} instead"}
            age = now - (starting.get("createdAt") or now * 1000) / 1000
            if age > START_TIMEOUT:
                return {"state": "needs_attention", "detail": "the terminal never reported which conversation it opened"}
            return {"state": "starting", "sb_session_id": starting.get("id"), "running_since": None}
        upd = {"running_since": None}
        # The terminal Relay last saw it in is gone from Switchboard: it is down now, even
        # though presence (from heartbeats, with nothing sent after a kill) has not lapsed yet.
        last_terminal = t["sb_session_id"] or (p["sb_session_id"] if p is not None else None)
        terminal_gone = bool(last_terminal) and last_terminal not in self._running_ids
        if (not terminal_gone and p is not None and p["archived_at"] is None and p["last_seen"] is not None
                and now - p["last_seen"] <= self.presence_timeout):
            # Online but not in any Switchboard terminal here: running somewhere else. Leave it.
            return {**upd, "state": "running", "detail": "online outside a Switchboard terminal"}
        if t["state"] == "needs_attention":
            return upd
        if t["restore_id"]:
            gone = exited.get(t["restore_id"])
            if gone is not None:
                upd["detail"] = f"the terminal exited (code {gone.get('exitCode')}) before opening the conversation"
                upd["restore_id"] = None
            elif now - (t["restore_sent_at"] or 0) < PENDING_TIMEOUT:
                return {**upd, "state": "restoring"}
            else:
                upd["restore_id"] = None
                upd["detail"] = t["detail"] or "the host did not start the terminal"
        if t["attempts"] >= MAX_ATTEMPTS:
            return {**upd, "state": "needs_attention",
                    "detail": f"gave up after {t['attempts']} attempts" + (f": {upd.get('detail') or t['detail']}" if (upd.get('detail') or t['detail']) else "")}
        if now < t["next_attempt_at"]:
            return {**upd, "state": "retrying"}
        if launched or now - last_launch < LAUNCH_SPACING:
            return {**upd, "state": "pending"}
        attempts = t["attempts"] + 1
        return {**upd, "_launch": True, "state": "restoring", "attempts": attempts,
                "restore_id": f"relay-restore-{t['participant_id']}-{secrets.token_hex(4)}",
                "restore_sent_at": now, "next_attempt_at": now + backoff(attempts)}

    def restore_result(self, restore_id: str, ok: bool, session_id: str | None = None,
                       error: str | None = None, status: int | None = None) -> dict[str, Any]:
        """A host's outcome for a restore request. A 4xx from Switchboard (unknown agent,
        bad folder or ID) will not fix itself, so it needs attention at once."""
        with self.tx() as c:
            t = c.execute("SELECT * FROM keep_active WHERE restore_id = ?", (restore_id,)).fetchone()
            if t is None:
                return {"known": False}
            if ok:
                c.execute("UPDATE keep_active SET state = 'starting', sb_session_id = ?, detail = NULL, updated_at = ?"
                          " WHERE participant_id = ?", (session_id, _now(), t["participant_id"]))
            else:
                permanent = status is not None and 400 <= status < 500 and status not in (408, 409, 429)
                c.execute(
                    "UPDATE keep_active SET state = ?, detail = ?, restore_id = NULL, updated_at = ? WHERE participant_id = ?",
                    ("needs_attention" if permanent else "retrying", (error or "launch failed")[:500], _now(),
                     t["participant_id"]),
                )
        self._emit("participants", {})
        return {"known": True}
