"""Wakes: who can be woken, how many a sender gets, and what became of each one.

A wake asks a harness to start a turn. Three things are kept apart, because each says more than the
one before: the harness took the prompt (`status`), the agent's turn started because of it
(`turn_started`) and the agent has read the message (`read`). Any of them can be unknown.
"""

from __future__ import annotations

import json
from typing import Any

# (default, lowest, highest), changeable in Relay's settings.
WAKE_LIMITS = {
    "wake_window_minutes": (10, 1, 1440),  # the window both limits count in
    "wakes_per_pair": (15, 1, 500),        # one sender waking one agent
    "wakes_per_sender": (50, 1, 2000),     # one sender waking anyone
}
SETTLED = ("delivered", "failed", "not_requested", "not_needed")


class WakesMixin:
    """Mixed into Store."""

    # -- settings -------------------------------------------------------------------------------

    def _wake_limit(self, c: Any, key: str) -> int:
        row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row is not None else WAKE_LIMITS[key][0]

    def wake_limits(self) -> dict[str, int]:
        with self.tx() as c:
            return {k: self._wake_limit(c, k) for k in WAKE_LIMITS}

    def set_wake_limit(self, key: str, value: Any) -> dict[str, int]:
        from .store import NotFound, RelayError

        if key not in WAKE_LIMITS:
            raise NotFound(f"no setting {key!r}")
        _, low, high = WAKE_LIMITS[key]
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise RelayError(f"{key} must be a whole number from {low} to {high}")
        with self.tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT DO UPDATE SET value = excluded.value",
                      (key, json.dumps(value)))
        self._emit("participants", {})
        return self.wake_limits()

    # -- limits ---------------------------------------------------------------------------------

    def _wakes_used(self, c: Any, sender: str, since: float, recipient: str | None = None) -> int:
        """Prompts `sender` has caused since then: messages that went out together count once, and so
        do those still waiting to go out together. (How many messages may be sent is another limit.)"""
        who, args = ("AND participant_id = ?", (recipient,)) if recipient else ("", ())
        return c.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT participant_id, sent_at FROM wakes WHERE sender_id = ?"
            f" AND state IN ('sent', 'pending') AND COALESCE(sent_at, created_at) > ? {who})", (sender, since, *args)).fetchone()[0]

    def _wake_limit_reached(self, c: Any, sender: str, recipient: str, now: float, configured: bool) -> str | None:
        """Why this sender may not wake this agent now, or None."""
        if c.execute("SELECT 1 FROM wakes WHERE sender_id = ? AND participant_id = ? AND state = 'pending'",
                     (sender, recipient)).fetchone():
            return None  # joins a wake that is already going out
        minutes = self._wake_limit(c, "wake_window_minutes")
        since = now - minutes * 60
        window = f"in {minutes} minute{'s' if minutes != 1 else ''}, which is the limit"
        pair = self._wake_limit(c, "wakes_per_pair")
        if self._wakes_used(c, sender, since, recipient) >= pair:
            return f"you have already woken them {pair} times {window}"
        total = self._wake_limit(c, "wakes_per_sender")
        if not configured and self._wakes_used(c, sender, since) >= total:
            return f"you have already woken agents {total} times {window}"
        return None

    # -- who can be woken -----------------------------------------------------------------------

    def _wake_problem(self, row: Any, now: float) -> str | None:
        """Why a wake can't start this agent's turn right now, in two or three words, or None."""
        if not self._is_online(row, now):
            return "offline"
        if row["wake_problem"]:
            return row["wake_problem"]
        # A listener hook is away while the woken turn runs; relay-bridge asks all the time.
        if row["wake_outstanding"] or (
                row["wake_listener_at"] is not None and now - row["wake_listener_at"] <= self.presence_timeout):
            return None
        return "listener unavailable"

    # -- what became of a wake ------------------------------------------------------------------

    def _wake_report(self, c: Any, message_id: int, pid: str, granted: str, reason: str | None, now: float) -> dict[str, Any]:
        m = c.execute("SELECT m.conversation_id, conv.kind FROM messages m JOIN conversations conv ON conv.id = m.conversation_id"
                      " WHERE m.id = ?", (message_id,)).fetchone()
        if m["kind"] == "dm":
            r = c.execute("SELECT last_read_message_id FROM read_state WHERE participant_id = ? AND conversation_id = ?",
                          (pid, m["conversation_id"])).fetchone()
            read = r is not None and r["last_read_message_id"] >= message_id
        else:
            r = c.execute("SELECT read_at FROM mentions WHERE participant_id = ? AND message_id = ?", (pid, message_id)).fetchone()
            read = r is not None and r["read_at"] is not None
        out: dict[str, Any] = {"recipient_id": pid, "status": "not_requested", "turn_started": None, "read": read, "error": reason}
        w = c.execute("SELECT * FROM wakes WHERE message_id = ? AND participant_id = ? AND kind != 'ack' ORDER BY id DESC LIMIT 1",
                      (message_id, pid)).fetchone()
        if granted != "immediate" or w is None:
            return out
        out |= self._wake_state(c, w, now)
        # A channel wake carries the posts and marks them read as it goes out, so that proves nothing
        # until the harness has it.
        if m["kind"] != "dm" and out["status"] in ("pending", "queued", "failed", "uncertain"):
            out["read"] = False
        return out

    def _wake_state(self, c: Any, w: Any, now: float) -> dict[str, Any]:
        """How far one wake got: status, turn_started and error."""
        from .store import TURN_HOLD, WAKE_CONFIRM_WAIT

        p = c.execute("SELECT * FROM participants WHERE id = ?", (w["participant_id"],)).fetchone()
        out: dict[str, Any] = {"status": "pending", "turn_started": True if w["turn_started_at"] else None, "error": None}
        if w["state"] == "dropped":
            out["status"] = "not_needed"  # read some other way before the wake went out
        elif w["state"] == "pending":
            busy = p["turn_events"] and p["turn_busy_at"] is not None and now - p["turn_busy_at"] < TURN_HOLD
            out["status"] = "batched" if busy else "pending"
            if not self._is_online(p, now):
                out["error"] = "they went offline before it was sent. It goes out if they come back"
        else:
            state = w["transport_state"] or "pending"
            if state == "uncertain" and not w["transport_detail"] and now - (w["transport_at"] or now) < WAKE_CONFIRM_WAIT:
                state = "queued"  # handed to the harness; confirming takes a moment
            out["status"] = state
            if state in ("failed", "uncertain"):
                out["error"] = w["transport_detail"] or None
        return out

    def wake_reports(self, message_id: int) -> list[dict[str, Any]]:
        """The wake of a DM's recipient, or of each agent a channel post notified."""
        from .store import _now

        now = _now()
        with self.tx() as c:
            m = c.execute("SELECT m.*, conv.kind AS conv_kind FROM messages m JOIN conversations conv ON conv.id = m.conversation_id"
                          " WHERE m.id = ?", (message_id,)).fetchone()
            if m["conv_kind"] == "dm":
                to = [(r["participant_id"], m["granted_delivery"], m["downgrade_reason"]) for r in c.execute(
                    "SELECT participant_id FROM conversation_members WHERE conversation_id = ? AND participant_id != ?",
                    (m["conversation_id"], m["sender_id"]))]
            else:
                to = [(r["participant_id"], r["granted_delivery"], r["downgrade_reason"]) for r in c.execute(
                    "SELECT * FROM mentions WHERE message_id = ? ORDER BY rowid", (message_id,))]
            return [self._wake_report(c, message_id, pid, granted, why, now) for pid, granted, why in to]

    def wake_sender_told(self, message_id: int) -> None:
        """The sender has just been shown how this message's wakes went, failures included."""
        with self.tx() as c:
            c.execute("UPDATE wakes SET sender_told = 1 WHERE message_id = ? AND kind != 'ack' AND (transport_state = 'failed'"
                      " OR (transport_state = 'uncertain' AND transport_detail != ''))", (message_id,))

    def _wake_failures(self, c: Any, sender: str) -> list[dict[str, Any]]:
        """Wakes of this sender's messages that went wrong since it was last told, each given once.
        One whose message has been read by now is dropped: nothing is left to act on."""
        from .store import WAKE_CONFIRM_WAIT, _now

        now = _now()
        rows = c.execute(
            "SELECT w.*, m.granted_delivery FROM wakes w JOIN messages m ON m.id = w.message_id"
            " JOIN participants p ON p.id = w.participant_id WHERE w.sender_id = ? AND w.kind != 'ack' AND w.sender_told = 0 AND w.created_at > ?"
            " AND (w.transport_state = 'failed' OR (w.transport_state = 'uncertain' AND w.transport_at < ?)"
            " OR (w.state = 'pending' AND w.created_at < ? AND (p.last_seen IS NULL OR p.last_seen < ?))) ORDER BY w.id",
            (sender, now - 86400, now - WAKE_CONFIRM_WAIT, now - WAKE_CONFIRM_WAIT, now - self.presence_timeout)).fetchall()
        out = []
        for w in rows:
            c.execute("UPDATE wakes SET sender_told = 1 WHERE id = ?", (w["id"],))
            r = self._wake_report(c, w["message_id"], w["participant_id"], "immediate", None, now)
            if not r["read"]:
                out.append({**r, "message_id": w["message_id"]})
        return out
