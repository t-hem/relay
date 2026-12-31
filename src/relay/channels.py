"""Channels: create, rename, topic, archive, and each channel's own delivery settings.

A channel's numeric ID never changes, so renaming it breaks no unread position or reference.
Archiving keeps the history readable and refuses new posts. #general is the default channel and
can be neither renamed nor archived.

Each channel has two participant lists, which deliver its posts as immediate messages where the
recipient can be woken:
- `receive_immediate`: agents that get every post in the channel, not only when @mentioned;
- `send_immediate`: participants whose posts reach every online agent.
and two numbers for the earlier posts shown before new ones (`context_messages`,
`context_minutes`). These replace the old global `general_*` settings, which are moved into
#general's settings once.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from .config import HUMAN_ID, OPERATOR

CHANNEL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
DEFAULT_CHANNEL = "general"
TOPIC_MAX = 300

CHANNEL_LISTS = {
    "receive_immediate": "Agents that get every post in this channel as an immediate message",
    "send_immediate": "Participants whose posts in this channel go to every online agent as immediate",
}
# (default, lowest, highest)
CHANNEL_NUMBERS = {
    "context_messages": (10, 0, 50),   # earlier posts shown before new ones
    "context_minutes": (30, 0, 1440),  # how far before the first new post they may go
}
# The global settings these replace, by channel setting.
LEGACY_GENERAL = {
    "receive_immediate": "general_receive_immediate",
    "send_immediate": "general_send_immediate",
    "context_messages": "general_context_messages",
    "context_minutes": "general_context_minutes",
}


class ChannelsMixin:
    """Mixed into Store; uses its tx(), _emit() and error types."""

    # -- lookup ---------------------------------------------------------------------------------

    def _channel_row(self, c: Any, ref: str | int) -> Any:
        """A channel by numeric ID, '#name' or 'name'."""
        from .store import NotFound

        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            row = c.execute("SELECT * FROM conversations WHERE kind = 'channel' AND id = ?", (int(ref),)).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM conversations WHERE kind = 'channel' AND name = ?", (str(ref).lstrip("#").lower(),)
            ).fetchone()
        if row is None:
            raise NotFound(f"no channel {ref if str(ref).isdigit() else '#' + str(ref).lstrip('#')}")
        return row

    def channel_setting(self, c: Any, cid: int, key: str) -> Any:
        row = c.execute("SELECT value FROM channel_settings WHERE conversation_id = ? AND key = ?", (cid, key)).fetchone()
        if key in CHANNEL_NUMBERS:
            return json.loads(row["value"]) if row else CHANNEL_NUMBERS[key][0]
        return json.loads(row["value"]) if row else []

    def _channel_info(self, c: Any, row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "topic": row["topic"] or "",
            "archived": row["archived_at"] is not None,
            "archived_at": row["archived_at"],
            "default": row["name"] == DEFAULT_CHANNEL,
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "settings": {k: self.channel_setting(c, row["id"], k) for k in (*CHANNEL_LISTS, *CHANNEL_NUMBERS)},
        }

    def list_channels(self, include_archived: bool = True) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM conversations WHERE kind = 'channel' ORDER BY name = ? DESC, name", (DEFAULT_CHANNEL,)
            ).fetchall()
            return [self._channel_info(c, r) for r in rows if include_archived or r["archived_at"] is None]

    def get_channel(self, ref: str | int) -> dict[str, Any]:
        with self.tx() as c:
            return self._channel_info(c, self._channel_row(c, ref))

    # -- changes --------------------------------------------------------------------------------

    def _check_name(self, c: Any, name: str, cid: int | None = None) -> str:
        from .store import RelayError

        name = name.strip().lstrip("#").lower()
        if not CHANNEL_NAME.match(name):
            raise RelayError("a channel name is 1-32 lowercase letters, digits, - or _, starting with a letter or digit")
        clash = c.execute("SELECT id FROM conversations WHERE name = ?", (name,)).fetchone()
        if clash is not None and clash["id"] != cid:
            raise RelayError(f"#{name} already exists")
        return name

    def _check_topic(self, topic: str) -> str:
        from .store import RelayError

        topic = " ".join(topic.split())
        if len(topic) > TOPIC_MAX:
            raise RelayError(f"a topic is at most {TOPIC_MAX} characters")
        return topic

    def create_channel(self, name: str, topic: str = "", created_by: str | None = None) -> dict[str, Any]:
        """`created_by` is who asks: the operator, or an agent with channel.create (which then manages
        the channel if it has channel.manage)."""
        with self.tx() as c:
            if created_by is not None:
                self._require(c, created_by, "channel.create", what="creating a channel")
            name = self._check_name(c, name)
            cur = c.execute(
                "INSERT INTO conversations (kind, name, topic, created_by, created_at) VALUES ('channel', ?, ?, ?, ?)",
                (name, self._check_topic(topic), created_by, time.time()),
            )
            info = self._channel_info(c, c.execute("SELECT * FROM conversations WHERE id = ?", (cur.lastrowid,)).fetchone())
        self._emit("channels", {"id": info["id"]})
        return info

    def update_channel(
        self, ref: str | int, name: str | None = None, topic: str | None = None, archived: bool | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        from .store import RelayError

        with self.tx() as c:
            row = self._channel_row(c, ref)
            if actor is not None:
                self._require_manage(c, actor, row)
            default = row["name"] == DEFAULT_CHANNEL
            if name is not None and name.strip().lstrip("#").lower() != row["name"]:
                if default:
                    raise RelayError(f"#{DEFAULT_CHANNEL} is the default channel and keeps its name")
                c.execute("UPDATE conversations SET name = ? WHERE id = ?", (self._check_name(c, name, row["id"]), row["id"]))
            if topic is not None:
                c.execute("UPDATE conversations SET topic = ? WHERE id = ?", (self._check_topic(topic), row["id"]))
            if archived is not None:
                if archived and default:
                    raise RelayError(f"#{DEFAULT_CHANNEL} is the default channel and can't be archived")
                if archived and row["archived_at"] is None:
                    c.execute("UPDATE conversations SET archived_at = ? WHERE id = ?", (time.time(), row["id"]))
                elif not archived:
                    c.execute("UPDATE conversations SET archived_at = NULL WHERE id = ?", (row["id"],))
            info = self._channel_info(c, c.execute("SELECT * FROM conversations WHERE id = ?", (row["id"],)).fetchone())
        self._emit("channels", {"id": info["id"]})
        return info

    def set_channel_setting(
        self, ref: str | int, key: str, participant_ids: list[str] | None = None, value: int | None = None,
        actor: str | None = None,
    ) -> dict[str, Any]:
        from .store import Forbidden, NotFound, RelayError

        with self.tx() as c:
            row = self._channel_row(c, ref)
            cid = row["id"]
            if actor is not None:
                self._require_manage(c, actor, row)
                if key in CHANNEL_LISTS and actor != HUMAN_ID:
                    raise Forbidden(f"{key} decides who gets woken; only {OPERATOR} changes it")
            if key in CHANNEL_NUMBERS:
                _, low, high = CHANNEL_NUMBERS[key]
                if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
                    raise RelayError(f"{key} must be a whole number from {low} to {high}")
                stored: Any = value
            elif key in CHANNEL_LISTS:
                if participant_ids is None:
                    raise RelayError(f"{key} takes participant_ids")
                stored = list(dict.fromkeys(participant_ids))
                known = {r["id"] for r in c.execute(
                    f"SELECT id FROM participants WHERE id IN ({','.join('?' * len(stored))})", stored)} if stored else set()
                missing = [i for i in stored if i not in known]
                if missing:
                    raise NotFound(f"no participant {missing[0]!r}")
            else:
                raise NotFound(f"no channel setting {key!r}")
            c.execute(
                "INSERT INTO channel_settings (conversation_id, key, value) VALUES (?, ?, ?)"
                " ON CONFLICT DO UPDATE SET value = excluded.value",
                (cid, key, json.dumps(stored)),
            )
            info = self._channel_info(c, c.execute("SELECT * FROM conversations WHERE id = ?", (cid,)).fetchone())
        self._emit("channels", {"id": cid})
        self._emit("participants", {})
        return info

    # -- housekeeping ---------------------------------------------------------------------------

    def _strip_from_channel_lists(self, c: Any, ids: list[str]) -> None:
        gone = set(ids)
        for r in c.execute(
            f"SELECT conversation_id, key, value FROM channel_settings WHERE key IN ({','.join('?' * len(CHANNEL_LISTS))})",
            list(CHANNEL_LISTS),
        ).fetchall():
            kept = [p for p in json.loads(r["value"]) if p not in gone]
            c.execute("UPDATE channel_settings SET value = ? WHERE conversation_id = ? AND key = ?",
                      (json.dumps(kept), r["conversation_id"], r["key"]))

    def _move_general_settings(self, c: Any) -> None:
        """Move the old global general_* settings into #general's own settings, once."""
        general = c.execute("SELECT id FROM conversations WHERE kind = 'channel' AND name = ?", (DEFAULT_CHANNEL,)).fetchone()
        if general is None:
            return
        for key, legacy in LEGACY_GENERAL.items():
            row = c.execute("SELECT value FROM settings WHERE key = ?", (legacy,)).fetchone()
            if row is None:
                continue
            c.execute(
                "INSERT INTO channel_settings (conversation_id, key, value) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (general["id"], key, row["value"]),
            )
            c.execute("DELETE FROM settings WHERE key = ?", (legacy,))
