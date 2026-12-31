"""External agents: programs with their own inference loop, connected by a token.

To the rest of Relay one is an agent like any other (`kind` 'agent', `harness` 'external'): it has a
username, roles, wake limits and unread messages. What differs is how it is bound. There is no
harness process to find: the operator creates it in Settings and gives its program the token, and it is
online while that program's WebSocket (external_api.py) is open. docs/external-agents.md is the
contract such a program is written against.

A wake is kept in `external_wakes` until the program confirms it, so one that was on its way when
the connection broke goes out again, with the same ID.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
import uuid
from typing import Any

from .config import HUMAN_ID

HARNESS = "external"


def hashed(token: str) -> str:
    """How a token is stored: Relay can check one, but not show it again."""
    return hashlib.sha256(token.encode()).hexdigest()


class ExternalMixin:
    """Mixed into Store."""

    # -- the operator's side ----------------------------------------------------------------------

    def create_external(self, username: str, application: str = "", responsibilities: str = "") -> dict[str, Any]:
        """A new external agent and its token, which is shown only this once."""
        from .store import _new_id

        pid, token, now = _new_id("agt"), "rly_" + secrets.token_urlsafe(32), time.time()
        with self.tx() as c:
            handle, low = self._check_handle(c, username, pid)
            c.execute("INSERT INTO participants (id, kind, lifetime, harness, app_token, created_at, tools_revision, activity_remind_at)"
                      " VALUES (?, 'agent', 'permanent', ?, ?, ?, 2, 0)", (pid, HARNESS, hashed(token), now))
            self._take_handle(c, pid, handle, low, "username")
            c.execute("INSERT INTO harness_sessions (harness, session_id, participant_id, created_at, ended_at) VALUES (?, ?, ?, ?, ?)",
                      (HARNESS, pid, pid, now, now))
        self.set_profile(pid, application=application, responsibilities=responsibilities)
        return {"participant": self.get_participant(pid), "token": token}

    def _external(self, c: Any, pid: str) -> Any:
        from .store import NotFound

        row = c.execute("SELECT * FROM participants WHERE id = ? AND harness = ? AND archived_at IS NULL", (pid, HARNESS)).fetchone()
        if row is None:
            raise NotFound(f"no external agent {pid!r}")
        return row

    def new_external_token(self, pid: str) -> dict[str, Any]:
        """Replaces its token. The old one stops working at once."""
        token = "rly_" + secrets.token_urlsafe(32)
        with self.tx() as c:
            self._external(c, pid)
            c.execute("UPDATE participants SET app_token = ? WHERE id = ?", (hashed(token), pid))
        return {"participant": self.get_participant(pid), "token": token}

    def remove_external(self, pid: str) -> None:
        """Its token stops working and it is archived. Its messages stay."""
        with self.tx() as c:
            self._external(c, pid)
            c.execute("UPDATE participants SET app_token = NULL, archived_at = ? WHERE id = ?", (time.time(), pid))
            c.execute("DELETE FROM external_wakes WHERE participant_id = ?", (pid,))
        self.session_end(HARNESS, pid)

    # -- its connection ---------------------------------------------------------------------

    def external_connect(self, pid: str, host: str = "", model: str = "", busy: bool = False, resume: bool = False) -> dict[str, Any] | None:
        """Its WebSocket opened. Nothing else would tell it what came while it was away, so that
        wakes it now: everything unread for a program that has just started, and for one that only
        lost its connection (`resume`) whatever it hasn't been woken for. Returns a wake that was
        on its way when the connection broke, to be sent again."""

        now = time.time()
        with self.tx() as c:
            row = self._external(c, pid)
            sent = c.execute("SELECT * FROM external_wakes WHERE participant_id = ?", (pid,)).fetchone()
            c.execute("UPDATE harness_sessions SET ended_at = NULL WHERE harness = ? AND session_id = ?", (HARNESS, pid))
            c.execute("UPDATE participants SET last_seen = ?, wake_listener_at = ?, wake_outstanding = 0, turn_events = 1, turn_busy_at = ?,"
                      " host = ?, model = ?, delivery_modes = 'immediate', active_at = COALESCE(active_at, ?) WHERE id = ?",
                      (now, now, now if busy or sent else None, host[:80] or row["host"], model[:80] or row["model"], now, pid))
        if sent is not None and not self._still_visible(pid, json.loads(sent["message_ids"])):
            self.record_delivery(HARNESS, pid, json.loads(sent["wake_ids"]), sent["id"], "failed", "they can no longer see that channel",
                                 transport=HARNESS)
            with self.tx() as c:
                c.execute("DELETE FROM external_wakes WHERE id = ?", (sent["id"],))
                if not busy:
                    c.execute("UPDATE participants SET turn_busy_at = NULL WHERE id = ?", (pid,))
            sent = None
        on_its_way = set(json.loads(sent["message_ids"])) if sent else set()
        with self.tx() as c:
            for m in self._unread_rows(c, pid):
                if m["id"] not in on_its_way:
                    self._wake_again(c, pid, m["id"], m["sender_id"], "dm" if m["channel"] is None else "mention", resume)
            for a in self._untold_acks(c, pid, waking=False):
                self._wake_again(c, pid, a["message_id"], a["participant_id"], "ack", False)
            if self._untold_dismissals(c, pid, waking=False):
                self._add_wake(c, pid, None, HUMAN_ID, "attention")
        self._emit("participants", {})
        return self._external_wake(sent) if sent else None

    def _still_visible(self, pid: str, message_ids: list[int]) -> bool:
        with self.tx() as c:
            return all(r["kind"] == "dm" or self._allowed(c, pid, "channel.view", r["id"]) for r in c.execute(
                "SELECT DISTINCT conv.id, conv.kind FROM conversations conv JOIN messages m ON m.conversation_id = conv.id"
                f" WHERE m.id IN ({','.join('?' * len(message_ids))})", message_ids).fetchall())

    def _wake_again(self, c: Any, pid: str, message_id: int, sender: str, kind: str, only_new: bool) -> None:
        """Ask for a wake about this message, on its earlier wake if it had one (which then counts
        once towards the sender's limits). With `only_new`, not if that one arrived."""
        w = c.execute("SELECT * FROM wakes WHERE participant_id = ? AND message_id = ? AND sender_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                      (pid, message_id, sender, kind)).fetchone()
        if w is None:
            self._add_wake(c, pid, message_id, sender, kind)
        elif not (only_new and w["transport_state"] == "delivered"):
            c.execute("UPDATE wakes SET state = 'pending', sent_at = NULL, transport = NULL, delivery_id = NULL, transport_state = NULL,"
                      " transport_detail = NULL, transport_at = NULL WHERE id = ?", (w["id"],))

    def _external_wake(self, row: Any) -> dict[str, Any]:
        ids = json.loads(row["message_ids"])
        return {"id": row["id"], "text": row["text"], "message_ids": ids, "messages": self.message_facts(ids)}

    def message_facts(self, message_ids: list[int]) -> list[dict[str, Any]]:
        """Who sent each message and where, for a program to decide on. The caller has checked that it may be seen."""
        files = self.files_of(message_ids)
        acks: dict[int, list[dict[str, Any]]] = {}
        for a in self._all("SELECT a.*, p.username FROM message_acks a JOIN participants p ON p.id = a.participant_id"
                           f" WHERE a.message_id IN ({','.join('?' * len(message_ids))}) ORDER BY a.at", message_ids):
            acks.setdefault(a["message_id"], []).append({"participant_id": a["participant_id"], "username": a["username"],
                                                         "status": a["status"], "at": a["at"]})
        return [{"message_id": r["id"], "sender_id": r["sender_id"], "sender_username": r["username"],
                 "channel": None if r["kind"] == "dm" else f"#{r['name']}", "reply_to": r["reply_to"], "acknowledgements": acks.get(r["id"], []),
                 "files": [{k: f[k] for k in ("file_id", "name", "size", "media_type", "available")} for f in files.get(r["id"], [])]} for r in self._all(
            "SELECT m.id, m.sender_id, m.reply_to, p.username, conv.kind, conv.name FROM messages m JOIN participants p ON p.id = m.sender_id"
            f" JOIN conversations conv ON conv.id = m.conversation_id WHERE m.id IN ({','.join('?' * len(message_ids))}) ORDER BY m.id", message_ids)]

    def external_poll(self, pid: str, busy: bool) -> dict[str, Any]:
        """Keeps it online and hands out the next wake. There is one at a time: until that is
        confirmed and the turn is over, more is collected for the next."""
        if not self.session_heartbeat(HARNESS, pid)["current"]:
            return {"current": False, "wake": None}
        now = time.time()
        with self.tx() as c:
            if busy:  # its turn may take longer than Relay waits for a harness that went quiet
                c.execute("UPDATE participants SET turn_busy_at = ? WHERE id = ?", (now, pid))
            if c.execute("SELECT 1 FROM external_wakes WHERE participant_id = ?", (pid,)).fetchone():
                c.execute("UPDATE participants SET wake_listener_at = ? WHERE id = ?", (now, pid))
                return {"current": True, "wake": None}
        out = self.wake_check(HARNESS, pid, transport=HARNESS)
        if not out["wake"]:
            return {"current": out["current"], "wake": None}
        row = {"id": f"wake_{uuid.uuid4().hex[:16]}", "text": out["wake"], "message_ids": json.dumps(sorted(set(out["message_ids"])))}
        with self.tx() as c:
            c.execute("INSERT INTO external_wakes (id, participant_id, wake_ids, message_ids, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (row["id"], pid, json.dumps(out["wake_ids"]), row["message_ids"], row["text"], now))
        self.record_delivery(HARNESS, pid, out["wake_ids"], row["id"], "queued", transport=HARNESS)
        return {"current": True, "wake": self._external_wake(row), "senders": out["senders"]}

    def external_received(self, pid: str, wake_id: str) -> None:
        """The program has the wake, and its turn begins. Confirming one again changes nothing about the wake."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM external_wakes WHERE id = ? AND participant_id = ?", (wake_id, pid)).fetchone()
            c.execute("DELETE FROM external_wakes WHERE id = ? AND participant_id = ?", (wake_id, pid))
        if row is not None:
            self.record_delivery(HARNESS, pid, json.loads(row["wake_ids"]), wake_id, "delivered", turn_started=True, transport=HARNESS)
        self.external_turn(pid, "start")

    def external_turn(self, pid: str, state: str) -> None:
        self.turn_event(HARNESS, pid, state)

    def external_notice(self, pid: str) -> str | None:
        """What a harness would add between two steps of a turn: new messages, failed wakes, reminders."""
        return self.inbox_notice(HARNESS, pid)["context"]
