"""Requests for the operator's attention: an agent needs an approval, an answer or anything else only they can give.

Each agent has at most one open, and a new one replaces it. Relay keeps it, also while the session is
closed, lists it in the web page, and has the agent's Switchboard flash the terminal
(`attention_changes`, carried out with each inventory). It closes when the agent clears it or the operator
dismisses it, here or in Switchboard. A dismissal wakes the agent, once: it is an event like an
acknowledgement, no message, and never an approval. `told_at` is when the agent was shown it. Until
then it is owed, and goes out with the next notice if a wake wasn't possible.
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from .config import HUMAN_ID, OPERATOR, attention_reminder
from . import agentjson, agentview

REASON_MAX = 2000  # as Switchboard has it
REMINDER_GAP = 3600.0  # seconds between reminders to one agent, which may have decided that its question needs none
PREFIX = "attn_"   # of the IDs: Relay leaves requests in Switchboard that aren't its own alone


class AttentionMixin:
    """Mixed into Store."""

    # -- the agent's side -----------------------------------------------------------------------

    def _open_attention(self, c: Any, pid: str) -> Any:
        return c.execute("SELECT * FROM attention_requests WHERE participant_id = ? AND closed_at IS NULL", (pid,)).fetchone()

    def request_attention(self, caller: Any, reason: str) -> dict[str, Any]:
        """Open a request, in place of the one that was open. The same reason again changes nothing."""
        from .store import RelayError

        me = self._require_bound(caller)
        reason = str(reason or "").strip()
        if not reason:
            raise RelayError(f"a request needs a reason that says what you need from {OPERATOR}")
        if (n := len(reason.encode("utf-16-le", "replace")) // 2) > REASON_MAX:  # counted as Switchboard does, where an emoji is two
            raise RelayError(f"the reason has {n} characters, and the most is {REASON_MAX}. Put the details in your own session")
        now = time.time()
        with self.tx() as c:
            self._settle_dismissals(c, me, now)
            before = self._open_attention(c, me)
            if before is not None and before["reason"] == reason:
                return {**self._attention_dict(before), "status": "already_open", "replaced": None}
            if before is not None:
                c.execute("UPDATE attention_requests SET closed_at = ?, closed_by = 'replaced' WHERE id = ?", (now, before["id"]))
            rid = PREFIX + secrets.token_hex(8)
            c.execute("INSERT INTO attention_requests (id, participant_id, reason, created_at) VALUES (?, ?, ?, ?)", (rid, me, reason, now))
            out = {**self._attention_dict(self._open_attention(c, me)), "status": "open", "replaced": before["reason"] if before else None}
        self._emit("participants", {})
        return out

    def clear_attention(self, caller: Any) -> dict[str, Any]:
        """The agent has what it needed, or no longer needs it."""
        me = self._require_bound(caller)
        now = time.time()
        with self.tx() as c:
            self._settle_dismissals(c, me, now)
            r = self._open_attention(c, me)
            if r is None:
                return {"status": "none_open", "reason": None}
            c.execute("UPDATE attention_requests SET closed_at = ?, closed_by = 'agent' WHERE id = ?", (now, r["id"]))
        self._emit("participants", {})
        return {**self._attention_dict(r), "status": "cleared"}

    @staticmethod
    def _attention_dict(r: Any) -> dict[str, Any]:
        return {"id": r["id"], "participant_id": r["participant_id"], "reason": r["reason"], "created_at": r["created_at"]}

    def _attention_reminder(self, c: Any, pid: str) -> str | None:
        """For the start of a turn, so that a request doesn't stay up once it is settled."""
        r = self._open_attention(c, pid)
        if r is None:
            return None
        return (agentjson if self.text_format == "json" else agentview).open_attention(self, pid, self._attention_dict(r))

    def question_reminder(self, harness: str, session_id: str, question: str) -> str | None:
        """An agent's turn ended on a question (`question` is a hash of it). Returns the reminder to call
        request_attention, unless it has a request open, was reminded of this question, or was reminded within REMINDER_GAP."""
        if not attention_reminder():
            return None
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?", (harness, session_id)).fetchone()
            if row is None or self._open_attention(c, row["participant_id"]) is not None:
                return None
            pid = row["participant_id"]
            last = c.execute("SELECT * FROM attention_reminders WHERE participant_id = ?", (pid,)).fetchone()
            if last is not None and (last["question"] == question or now - last["reminded_at"] < REMINDER_GAP):
                return None
            c.execute("INSERT OR REPLACE INTO attention_reminders (participant_id, question, reminded_at) VALUES (?, ?, ?)", (pid, question, now))
            # The reminder continues the turn. In a bridged session relay-bridge has reported this Stop as its end, usually
            # before the hook gets here, so hold wakes again until the next one. Only one already waiting can go out in between.
            c.execute("UPDATE participants SET turn_busy_at = ? WHERE id = ?", (now, pid))
        return agentview.tools(agentview.QUESTION_GUIDE, harness)

    # -- the operator's side --------------------------------------------------------------------------

    def open_attention(self) -> list[dict[str, Any]]:
        """What waits for the operator, the longest waiting first."""
        return [self._attention_dict(r) for r in self._all("SELECT * FROM attention_requests WHERE closed_at IS NULL ORDER BY created_at, id")]

    def dismiss_attention(self, request_id: str) -> dict[str, Any]:
        """The operator dismissed it. One that is closed already stays as it is, and nobody is woken again."""
        from .store import NotFound

        with self.tx() as c:
            r = c.execute("SELECT * FROM attention_requests WHERE id = ?", (request_id,)).fetchone()
            if r is None:
                raise NotFound(f"no request {request_id!r}")
            if r["closed_at"] is not None:
                return {"id": request_id, "dismissed": False}
            c.execute("UPDATE attention_requests SET closed_at = ?, closed_by = 'dismissed' WHERE id = ?", (time.time(), request_id))
            granted, _ = self._grant(c, r["participant_id"], "immediate", HUMAN_ID)
            if granted == "immediate":
                self._add_wake(c, r["participant_id"], None, HUMAN_ID, "attention")
        self._emit("participants", {})
        return {"id": request_id, "dismissed": True}

    # -- telling the agent ----------------------------------------------------------------------

    def _untold_dismissals(self, c: Any, pid: str, waking: bool) -> list[Any]:
        """Dismissals the agent hasn't been shown. Without `waking`, ones about to go out as a wake are left to it."""
        if not waking and c.execute("SELECT 1 FROM wakes WHERE kind = 'attention' AND state = 'pending' AND participant_id = ?", (pid,)).fetchone():
            return []
        return c.execute("SELECT * FROM attention_requests WHERE participant_id = ? AND closed_by = 'dismissed' AND told_at IS NULL"
                         " ORDER BY closed_at", (pid,)).fetchall()

    def _tell_dismissals(self, c: Any, pid: str, rows: list[Any], now: float) -> str:
        c.executemany("UPDATE attention_requests SET told_at = ? WHERE id = ?", [(now, r["id"]) for r in rows])
        return (agentjson if self.text_format == "json" else agentview).dismissed_attention(
            self, pid, [{**self._attention_dict(r), "closed_at": r["closed_at"]} for r in rows])

    def _untell_dismissals(self, c: Any, pid: str, told_at: float) -> None:
        """The wake that carried them failed: they are owed again."""
        c.execute("UPDATE attention_requests SET told_at = NULL WHERE participant_id = ? AND closed_by = 'dismissed' AND told_at = ?", (pid, told_at))

    def _settle_dismissals(self, c: Any, pid: str, now: float) -> None:
        """The agent has just said where it stands, so an earlier dismissal it hasn't heard of is old news."""
        c.execute("UPDATE attention_requests SET told_at = ? WHERE participant_id = ? AND closed_by = 'dismissed' AND told_at IS NULL", (now, pid))
        c.execute("UPDATE wakes SET state = 'dropped' WHERE participant_id = ? AND kind = 'attention' AND state = 'pending'", (pid,))

    # -- Switchboard ----------------------------------------------------------------------------

    def attention_changes(self, host: str, sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Take over dismissals made in one host's Switchboard, then return what it should change so that
        each terminal shows its agent's open request: {session_id, request}, where no request clears it."""
        out = []
        for s in sessions:
            if not s.get("id") or s.get("status", "running") != "running":
                continue
            shown = s.get("attentionRequest") or {}
            with self.tx() as c:
                want = self._attention_in(c, host, s)
            if want is not None and shown.get("id") == want["id"] and shown.get("dismissedAt"):
                self.dismiss_attention(want["id"])
                want = None
            if want is not None and shown.get("id") != want["id"]:
                out.append({"session_id": s["id"], "request": {"id": want["id"], "reason": want["reason"], "since": int(want["created_at"] * 1000)}})
            elif want is None and str(shown.get("id") or "").startswith(PREFIX):
                out.append({"session_id": s["id"], "request": None})
        return out

    def _attention_in(self, c: Any, host: str, s: dict[str, Any]) -> Any:
        """The open request of the agent this terminal shows now. After /clear or /resume, the agent that
        was in it before still has it on record, so the conversation Switchboard reports decides."""
        from .store import SWITCHBOARD_HARNESSES

        conv = s.get("conversation") or {}
        now_in = c.execute("SELECT h.participant_id FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                           " WHERE h.harness = ? AND h.session_id = ? AND p.host = ?",
                           (SWITCHBOARD_HARNESSES.get(conv.get("harness") or ""), conv.get("id"), host)).fetchone()
        if now_in is not None:
            return self._open_attention(c, now_in["participant_id"])
        for r in c.execute("SELECT a.*, p.last_seen, p.archived_at FROM attention_requests a JOIN participants p ON p.id = a.participant_id"
                           " WHERE a.closed_at IS NULL AND p.host = ? AND p.sb_session_id = ? ORDER BY a.created_at DESC", (host, s["id"])):
            if self._is_online(r, time.time()):
                return r
        return None
