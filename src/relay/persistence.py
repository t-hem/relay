"""Keep active, once a host's Switchboard owns persistence (step 8 of the overhaul).

While a host's Switchboard can't keep sessions alive itself, Relay's restore loop does it
(restore.py). Once the host reports a persistence list (GET /bridge/persistence answered), that
host is handed over, once and for good:

1. Relay stops restoring on that host (its persistence flips to 'switchboard').
2. Relay sends the host its kept-active entries to add (PUT /bridge/persistence/{conversationId}).
3. From then on Relay mirrors each entry's state from the list and sends changes from its own
   Keep active toggle: 'add' or 'remove', carried out by the host's sync loop.

Switchboard skips an entry while a session already shows that conversation, which covers a
restore Relay launched just before the handover. Nothing here ever launches a session.
"""

from __future__ import annotations

import time
from typing import Any

# Switchboard's entry states, as Relay's Keep active states.
SB_STATES = {"running": "running", "restoring": "restoring", "waiting": "pending", "failed": "needs_attention"}


class PersistenceMixin:
    """Mixed into Store."""

    def host_persistence(self, c: Any, host: str) -> str:
        row = c.execute("SELECT persistence FROM switchboard_hosts WHERE host = ?", (host,)).fetchone()
        return row["persistence"] if row else "relay"

    def reconcile_persistence(self, host: str, entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """`host` reported its Switchboard's persistence list. Hand the host over if it isn't
        yet, mirror states, and return what its sync loop should send."""
        now = time.time()
        by_conv = {e.get("conversationId"): e for e in entries if isinstance(e, dict) and e.get("conversationId")}
        puts, deletes = [], []
        with self.tx() as c:
            if self.host_persistence(c, host) != "switchboard":
                c.execute("UPDATE switchboard_hosts SET persistence = 'switchboard' WHERE host = ?", (host,))
                c.execute("UPDATE keep_active SET sb_pending = 'add', restore_id = NULL WHERE host = ? AND enabled = 1",
                          (host,))
                self._audit(c, "relay", "persistence.handover", {"host": host, "entries": len(by_conv)})
            for t in c.execute("SELECT * FROM keep_active WHERE host = ?", (host,)).fetchall():
                entry = self._entry_for(c, t, by_conv)
                if t["enabled"] and t["sb_pending"] == "add":
                    if entry is not None:
                        c.execute("UPDATE keep_active SET sb_pending = NULL WHERE participant_id = ?", (t["participant_id"],))
                    else:
                        puts.append({"participant_id": t["participant_id"], "conversationId": t["conversation_id"],
                                     "harness": t["harness"], "agent": t["sb_agent"], "cwd": t["cwd"],
                                     "label": t["label"] or None})
                        continue
                if not t["enabled"]:
                    if t["sb_pending"] == "remove":
                        if entry is not None:
                            deletes.append({"participant_id": t["participant_id"], "conversationId": entry["conversationId"]})
                        else:
                            c.execute("UPDATE keep_active SET sb_pending = NULL WHERE participant_id = ?", (t["participant_id"],))
                    continue
                if entry is None:
                    # Gone from Switchboard's list (removed there): Relay follows.
                    c.execute("UPDATE keep_active SET enabled = 0, state = 'pending', detail = NULL, updated_at = ?"
                              " WHERE participant_id = ?", (now, t["participant_id"]))
                    continue
                state = SB_STATES.get(str(entry.get("state")), "pending")
                c.execute(
                    "UPDATE keep_active SET state = ?, detail = ?, sb_session_id = ?, conversation_id = ?, updated_at = ?"
                    " WHERE participant_id = ?",
                    (state, (entry.get("detail") or None), entry.get("sessionId"), entry["conversationId"], now,
                     t["participant_id"]),
                )
        self._emit("participants", {})
        return {"persist_put": puts, "persist_delete": deletes}

    def _entry_for(self, c: Any, t: Any, by_conv: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        """The list entry for a kept-active row: by its conversation, else by any conversation
        the agent has had (either side may have followed a /clear first)."""
        if t["conversation_id"] in by_conv:
            return by_conv[t["conversation_id"]]
        for r in c.execute("SELECT session_id FROM harness_sessions WHERE participant_id = ? ORDER BY created_at DESC",
                           (t["participant_id"],)):
            if r["session_id"] in by_conv:
                return by_conv[r["session_id"]]
        return None
