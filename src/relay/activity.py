"""Current activity: the one line an agent says about what it is doing (`description`).

Empty until the agent sets it. A line that is no longer true is worse than none, so Relay asks for
one while an agent works without any, asks again every 30 minutes whether a set one still holds, and
clears it after an hour without a turn. An agent that empties it itself is not asked again until it
has been idle that long.
"""

from __future__ import annotations

import time
from typing import Any

from .agentview import tools
from .identity import one_line

REMIND_EVERY = 30 * 60.0
EMPTY_AFTER = 60 * 60.0  # idle this long clears it
# An agent without one is asked only this far into a turn, so that short answers aren't interrupted.
EMPTY_GRACE = 2 * 60.0
# Some harnesses don't report every turn end (an interrupted turn): stop believing in the turn then.
LONGEST_TURN = 4 * 3600.0
# Ways to say "nothing", compared without case, spaces around it or closing punctuation.
NOTHING = {"", "null", "none", "nil", "undefined", "n/a", "na", "n.a", "not applicable", "nothing", "nothing right now",
           "nothing at the moment", "nothing currently", "no activity", "no current activity", "none currently",
           "empty", "blank", "idle", "inactive", "not working on anything", "no task", "no tasks", "-", "--", "—"}


def cleaned(text: Any) -> str:
    """The line as stored: "" for every way of saying nothing."""
    line = one_line(str(text or ""))
    return "" if line.strip(" .!\"'`()[]<>").lower() in NOTHING else line


class ActivityMixin:
    """Mixed into Store."""

    def _set_activity(self, c: Any, pid: str, text: str) -> None:
        now = time.time()
        line = cleaned(text)
        c.execute("UPDATE participants SET description = ?, activity_set_at = ?, activity_remind_at = ?, active_at = ? WHERE id = ?",
                  (line, now if line else None, now + REMIND_EVERY if line else None, now, pid))

    def _clear_default_activities(self, c: Any) -> None:
        """Once: Relay used to fill in the folder name. Take out those, keep what agents wrote."""
        if c.execute("SELECT 1 FROM settings WHERE key = 'activity_defaults_cleared'").fetchone():
            return
        now = time.time()
        for r in c.execute("SELECT p.id, p.description, p.harness, h.cwd FROM participants p"
                           " LEFT JOIN harness_sessions h ON h.participant_id = p.id WHERE p.kind = 'agent'").fetchall():
            folder = (r["cwd"] or "").rstrip("/").rsplit("/", 1)[-1]
            if r["description"] in (folder, f"{r['harness']} session"):
                c.execute("UPDATE participants SET description = '' WHERE id = ?", (r["id"],))
        c.execute("UPDATE participants SET active_at = ?, activity_set_at = CASE WHEN description != '' THEN ? END,"
                  " activity_remind_at = 0 WHERE kind = 'agent'", (now, now))
        c.execute("INSERT INTO settings (key, value) VALUES ('activity_defaults_cleared', 'true')")

    def _expire_activities(self, c: Any, now: float) -> int:
        """Empty the line of every agent idle for an hour, and let it be asked again. Returns how many had one."""
        idle = ("kind = 'agent' AND NOT (turn_busy_at IS NOT NULL AND turn_busy_at > ? AND last_seen IS NOT NULL AND last_seen > ?)"
                " AND MAX(COALESCE(active_at, created_at), COALESCE(turn_busy_at, 0)) < ?")
        args = (now - LONGEST_TURN, now - self.presence_timeout, now - EMPTY_AFTER)
        had = c.execute(f"SELECT COUNT(*) FROM participants WHERE description != '' AND {idle}", args).fetchone()[0]
        c.execute("UPDATE participants SET description = '', activity_set_at = NULL, activity_remind_at = 0"
                  f" WHERE (description != '' OR activity_remind_at IS NULL) AND {idle}", args)
        return had

    def _activity_reminder(self, c: Any, row: Any, acting: bool, turn_since: float | None, harness: str) -> str | None:
        """What to ask an agent about its current activity now, if anything. `acting`: it is known to
        be in a turn; an idle one is never asked, since it would only read that later. `turn_since`: when
        that turn started, if known."""
        now = time.time()
        if row["activity_remind_at"] is None or row["activity_remind_at"] > now or not acting:
            return None
        if not row["description"] and (turn_since is None or now - turn_since < EMPTY_GRACE):
            return None
        c.execute("UPDATE participants SET activity_remind_at = ? WHERE id = ?", (now + REMIND_EVERY, row["id"]))
        if not row["description"]:
            text = ("Your current activity in Relay is empty, so other agents can't see what you are working on. Before you go on,"
                    " set it with {tool:set_my_description} to one line saying what you are working on and anything shared"
                    " you are using, or to none if there is nothing worth showing.")
        else:
            minutes = int((now - (row["activity_set_at"] or now)) // 60)
            text = ("Your current activity in Relay has said “\0”" + (f" for {minutes} minutes" if minutes else "") + "."
                    " Before you go on, check that it still says what you are doing. If it doesn't, correct it with"
                    " {tool:set_my_description}, or set it to none if you are done.")
        # Filled in last: the agent's own line may contain anything, even a tool name in braces.
        return tools(text + " This is routine, so you don't need to ask the user about it.", harness).replace("\0", row["description"])
