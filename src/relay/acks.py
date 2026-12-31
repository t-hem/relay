"""Acknowledgements: a status someone gives another participant's message, "I saw this" unless it says more.

Each participant has one status per message, which can change; `ack_history` keeps the earlier ones. A
new or changed status tells the message's author, and only them, by a wake of its own (`wakes.kind`
'ack'). It is no message: it has no ID and can't be answered or acknowledged. It carries no text either:
an explanation is a reply. It closes no task and grants no permission. `message_acks.told_at` is when the author was shown it. Until then it is still owed: it goes
out with the author's next wake, or, if a wake wasn't possible, with the next notice.
"""

from __future__ import annotations

import time
from typing import Any

from .config import HUMAN_ID
from . import agentjson, agentview


# What each status says. The order is the one shown to agents.
STATUSES = {
    "ack": "Acknowledged", "lgtm": "Looks good", "approved": "Approved", "blocked": "Blocked", "investigating": "Investigating",
    "in_progress": "In progress", "confirmed": "Confirmed", "false_positive": "False positive", "expected": "Expected",
    "duplicate": "Duplicate", "resolved": "Resolved",
}


class AcksMixin:
    """Mixed into Store."""

    def ack_message(self, caller: Any, message_id: int, note: str = "", status: str | None = None,
                    request_id: str | None = None) -> dict[str, Any]:
        """Set the caller's status on a message and wake its author if possible. It also counts as
        reading that message. The same status again changes nothing, and neither does a `request_id`
        that was used before, so a late retry can't undo a newer status."""
        from .store import NotFound, RelayError

        me = self._require_bound(caller)
        status = str(status or "ack").strip().lower()
        if status not in STATUSES:
            raise RelayError(f"{status[:40]!r} is no status. Use one of {', '.join(STATUSES)}")
        request_id = str(request_id or "").strip()[:80] or None
        with self.tx() as c:
            if str(note or "").strip():  # a client from before acknowledgements lost their note
                harness = c.execute("SELECT harness FROM participants WHERE id = ?", (me,)).fetchone()["harness"]
                raise RelayError(agentview.tools(
                    "nothing was recorded, because an acknowledgement can't carry a note. Send the text with {tool:send_dm}, or with"
                    " {tool:post_to_channel} and reply_to. Leave the note out to set only a status", harness))
            m = c.execute("SELECT m.*, conv.kind AS conv_kind, conv.name AS conv_name FROM messages m"
                          " JOIN conversations conv ON conv.id = m.conversation_id WHERE m.id = ?", (message_id,)).fetchone()
            if m is None:
                raise NotFound(f"no message {message_id}")
            if m["conv_kind"] == "channel":
                self._require(c, me, "channel.view", m["conversation_id"], what=f"reading #{m['conv_name']}")
            elif c.execute("SELECT 1 FROM conversation_members WHERE conversation_id = ? AND participant_id = ?",
                           (m["conversation_id"], me)).fetchone() is None:
                raise NotFound(f"no message {message_id}")
            author = m["sender_id"]
            if author == me:
                raise RelayError("that is your own message, and only someone else's can be acknowledged")
            now = time.time()
            before = c.execute("SELECT * FROM message_acks WHERE message_id = ? AND participant_id = ?", (message_id, me)).fetchone()
            out: dict[str, Any] = {"acknowledged": message_id, "author_id": author, "status": "acknowledged", "ack_status": status,
                                   "previous_status": before["status"] if before else None, "at": now, "wake": None}
            repeated = request_id and c.execute("SELECT 1 FROM ack_history WHERE message_id = ? AND participant_id = ? AND request_id = ?",
                                                (message_id, me, request_id)).fetchone()
            if before is not None and (repeated or before["status"] == status):
                return {**out, "status": "already_acknowledged", "ack_status": before["status"], "at": before["at"]}
            c.execute("INSERT INTO message_acks (message_id, participant_id, status, at) VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
                      " status = excluded.status, at = excluded.at, told_at = NULL", (message_id, me, status, now))
            c.execute("INSERT INTO ack_history (message_id, participant_id, status, request_id, at) VALUES (?, ?, ?, ?, ?)",
                      (message_id, me, status, request_id, now))
            self._ack_reads(c, me, m)
            sees = author == HUMAN_ID or m["conv_kind"] == "dm" or self._allowed(c, author, "channel.view", m["conversation_id"])
            if author == HUMAN_ID or not sees:  # the operator sees it in the web page; an author without access is told nothing
                c.execute("UPDATE message_acks SET told_at = ? WHERE message_id = ? AND participant_id = ?", (now, message_id, me))
            else:
                granted, reason = self._grant(c, author, "immediate", me)
                waiting = c.execute("SELECT 1 FROM wakes WHERE kind = 'ack' AND state = 'pending' AND message_id = ? AND participant_id = ?"
                                    " AND sender_id = ?", (message_id, author, me)).fetchone()
                if granted == "immediate" and not waiting:  # one that hasn't gone out yet will carry the new status
                    self._add_wake(c, author, message_id, me, "ack")
                out["wake"] = self._ack_wake(c, message_id, author, me, reason, now)
        self._emit("ack", {"message_id": message_id, "participant_id": me})
        return out

    def _ack_reads(self, c: Any, me: str, m: Any) -> None:
        self._mark_mentions_read(c, me, [m["id"]])
        if m["conv_kind"] == "dm":
            # A DM counts as read up to it only if nothing earlier in the DM is still unread.
            cur = c.execute("SELECT last_read_message_id FROM read_state WHERE participant_id = ? AND conversation_id = ?",
                            (me, m["conversation_id"])).fetchone()
            earlier = c.execute("SELECT 1 FROM messages WHERE conversation_id = ? AND sender_id != ? AND id > ? AND id < ?",
                                (m["conversation_id"], me, cur["last_read_message_id"] if cur else 0, m["id"])).fetchone()
            if earlier is None:
                self._advance_cursor(c, me, m["conversation_id"], m["id"])
        c.execute("UPDATE wakes SET state = 'dropped' WHERE participant_id = ? AND message_id = ? AND state = 'pending'", (me, m["id"]))

    def _ack_wake(self, c: Any, message_id: int, author: str, me: str, reason: str | None, now: float) -> dict[str, Any]:
        """How telling the author is going, in the shape of a wake report."""
        w = c.execute("SELECT * FROM wakes WHERE kind = 'ack' AND message_id = ? AND participant_id = ? AND sender_id = ?"
                      " ORDER BY id DESC LIMIT 1", (message_id, author, me)).fetchone()
        out = {"recipient_id": author, "status": "not_requested", "turn_started": None, "read": False,
               "error": reason.split(". ")[0] if reason else None}
        return out if w is None else {**out, "error": None, **self._wake_state(c, w, now)}

    def _untold_acks(self, c: Any, me: str, waking: bool) -> list[Any]:
        """Acknowledgements of `me`'s messages it hasn't been shown, oldest first, where it may still see
        the message. Without `waking`, ones about to go out as a wake are left to that wake."""
        rows = c.execute(
            "SELECT a.message_id, a.participant_id, a.at, a.status, m.body, m.created_at, m.conversation_id, conv.kind, conv.name"
            " FROM message_acks a JOIN messages m ON m.id = a.message_id JOIN conversations conv ON conv.id = m.conversation_id"
            " WHERE m.sender_id = ? AND a.told_at IS NULL" + ("" if waking else
            " AND NOT EXISTS (SELECT 1 FROM wakes w WHERE w.kind = 'ack' AND w.state = 'pending' AND w.message_id = a.message_id"
            " AND w.sender_id = a.participant_id)") + " ORDER BY a.at, a.message_id", (me,)).fetchall()
        return [r for r in rows if r["kind"] == "dm" or self._allowed(c, me, "channel.view", r["conversation_id"])]

    def _tell_acks(self, c: Any, me: str, rows: list[Any], now: float) -> str:
        """The text for these acknowledgements, which now count as shown."""
        c.executemany("UPDATE message_acks SET told_at = ? WHERE message_id = ? AND participant_id = ?",
                      [(now, r["message_id"], r["participant_id"]) for r in rows])
        found = [{**dict(r), "replies": [x["id"] for x in c.execute(
            "SELECT id FROM messages WHERE reply_to = ? AND sender_id = ? ORDER BY id", (r["message_id"], r["participant_id"]))]} for r in rows]
        return (agentjson if self.text_format == "json" else agentview).receipts(self, me, found)

    def _untell_acks(self, c: Any, me: str, told_at: float) -> None:
        """The wake that carried them failed: they are owed again."""
        c.execute("UPDATE message_acks SET told_at = NULL WHERE told_at = ? AND message_id IN (SELECT id FROM messages WHERE sender_id = ?)",
                  (told_at, me))
