"""Mention groups, @role, @here, and which parts of a post can mention anyone.

A group is a named set of participants that can be @mentioned together. Including someone in a
group grants them nothing (permissions.py). `@role` reaches the agents a role was given to, and
`@here` every online agent that can see the channel. All need a permission (mention.group for groups
and roles, mention.here), checked before the post is stored; a refused broad mention is recorded in the audit log.

Mentions inside code (fenced blocks or `inline`), quoted lines (starting with >) and escaped
mentions (\\@name) are text, not mentions: a pasted transcript must never wake anyone.
"""

from __future__ import annotations

import re
import time
from typing import Any

HERE = "here"
_FENCE = re.compile(r"(```|~~~).*?(\1|\Z)", re.S)
_INLINE = re.compile(r"`[^`\n]*`")
_QUOTE = re.compile(r"^[ \t]*>.*$", re.M)
_ESCAPED = re.compile(r"\\@")
_COLOR = re.compile(r"#[0-9a-f]{6}")
_WORD = re.compile(r"[\w-]")


def live_text(body: str) -> str:
    """The parts of a post that can mention: code, quotes and escaped @s blanked out (same
    length, so positions still match the original)."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))  # noqa: E731
    for pattern in (_FENCE, _INLINE, _QUOTE, _ESCAPED):
        body = pattern.sub(blank, body)
    return body


def has_token(text: str, name: str) -> bool:
    """`@name` as a whole word, case-insensitive."""
    low, needle = text.lower(), "@" + name.lower()
    i = low.find(needle)
    while i != -1:
        end = i + len(needle)
        if (i == 0 or not _WORD.match(low[i - 1])) and (end == len(low) or not _WORD.match(low[end])):
            return True
        i = low.find(needle, i + 1)
    return False


class MentionsMixin:
    """Mixed into Store."""

    # -- groups ---------------------------------------------------------------------------------

    def list_groups(self) -> list[dict[str, Any]]:
        with self.tx() as c:
            return [self._group_info(c, r) for r in c.execute("SELECT * FROM mention_groups ORDER BY position, lower(name)")]

    def _group_info(self, c: Any, row: Any) -> dict[str, Any]:
        return {"id": row["id"], "name": row["name"], "description": row["description"], "color": row["color"],
                "members": sorted(m["participant_id"] for m in c.execute(
                    "SELECT participant_id FROM mention_group_members WHERE group_id = ?", (row["id"],)))}

    def save_group(self, name: str, description: str = "", members: list[str] | None = None,
                   color: str | None = None, actor: str | None = None) -> dict[str, Any]:
        """Create a group (at the end of the order), or change an existing one's description, members and
        color ("" for none; None leaves it). Its name is reserved like a username, so it can't be mistaken
        for one participant."""
        from .identity import IdentityError
        from .store import NotFound, RelayError

        members = list(dict.fromkeys(members or []))
        if color:
            color = color.strip().lower()
            if not _COLOR.fullmatch(color):
                raise RelayError("a color looks like #3498db")
        with self.tx() as c:
            row = c.execute("SELECT * FROM mention_groups WHERE lower(name) = ?", (name.strip().lower(),)).fetchone()
            if row is None:
                try:
                    handle, low = self._check_handle(c, name, owner="")
                except IdentityError as e:
                    raise RelayError(str(e).replace("username", "group name")) from None
                cur = c.execute("INSERT INTO mention_groups (name, description, created_at, position)"
                                " VALUES (?, ?, ?, (SELECT COALESCE(MAX(position), -1) + 1 FROM mention_groups))",
                                (handle, description.strip(), time.time()))
                c.execute("INSERT INTO handles (handle_lower, handle, participant_id, kind, created_at)"
                          " VALUES (?, ?, NULL, 'group', ?)", (low, handle, time.time()))
                gid = cur.lastrowid
            else:
                gid = row["id"]
                c.execute("UPDATE mention_groups SET description = ? WHERE id = ?", (description.strip(), gid))
            if color is not None:
                c.execute("UPDATE mention_groups SET color = ? WHERE id = ?", (color, gid))
            known = {r["id"] for r in c.execute(
                f"SELECT id FROM participants WHERE id IN ({','.join('?' * len(members))})", members)} if members else set()
            if missing := [m for m in members if m not in known]:
                raise NotFound(f"no participant {missing[0]!r}")
            before = [m["participant_id"] for m in c.execute(
                "SELECT participant_id FROM mention_group_members WHERE group_id = ?", (gid,))]
            c.execute("DELETE FROM mention_group_members WHERE group_id = ?", (gid,))
            c.executemany("INSERT INTO mention_group_members (group_id, participant_id) VALUES (?, ?)",
                          [(gid, m) for m in members])
            self._audit(c, actor, "group.saved", {"group": gid, "before": sorted(before), "after": sorted(members)})
            info = self._group_info(c, c.execute("SELECT * FROM mention_groups WHERE id = ?", (gid,)).fetchone())
        self._emit("participants", {})
        return info

    def order_groups(self, ids: list[int], actor: str | None = None) -> list[dict[str, Any]]:
        """The operator's order, the first on top. A group left out (made meanwhile) goes after the ones named."""
        from .store import NotFound

        with self.tx() as c:
            now = [r["id"] for r in c.execute("SELECT id FROM mention_groups ORDER BY position, lower(name)")]
            ids = list(dict.fromkeys(ids))
            if missing := [i for i in ids if i not in now]:
                raise NotFound(f"no group {missing[0]}")
            order = ids + [i for i in now if i not in ids]
            c.executemany("UPDATE mention_groups SET position = ? WHERE id = ?", [(n, i) for n, i in enumerate(order)])
            self._audit(c, actor, "group.ordered", {"before": now, "after": order})
        self._emit("participants", {})
        return self.list_groups()

    def delete_group(self, gid: int, actor: str | None = None) -> None:
        from .store import NotFound

        with self.tx() as c:
            row = c.execute("SELECT * FROM mention_groups WHERE id = ?", (gid,)).fetchone()
            if row is None:
                raise NotFound(f"no group {gid}")
            c.execute("DELETE FROM mention_group_members WHERE group_id = ?", (gid,))
            c.execute("DELETE FROM mention_groups WHERE id = ?", (gid,))
            c.execute("DELETE FROM handles WHERE handle_lower = ? AND kind = 'group'", (row["name"].lower(),))
            self._audit(c, actor, "group.deleted", {"group": gid, "name": row["name"]})
        self._emit("participants", {})

    # -- roles ----------------------------------------------------------------------------------

    def _mention_roles(self, c: Any) -> list[dict[str, Any]]:
        """The roles a post can mention, topmost first. Not `everyone` (that is what @here is for), nor
        `app`: it is the same for every app, and a word that posts about code use after an @. A name
        that a group or participant had before roles could be mentioned stays theirs."""
        from .permissions import APP, EVERYONE, ROLE_ORDER

        return [{"name": r["id"], "description": r["description"], "members": [m["participant_id"] for m in c.execute(
                    "SELECT participant_id FROM participant_roles WHERE role_id = ? ORDER BY participant_id", (r["id"],))]}
                for r in c.execute(f"SELECT * FROM roles WHERE id NOT IN (?, ?) AND id NOT IN (SELECT handle_lower FROM handles)"
                                   f" ORDER BY {ROLE_ORDER}", (EVERYONE, APP)).fetchall()]

    def mention_roles(self) -> list[dict[str, Any]]:
        with self.tx() as c:
            return self._mention_roles(c)

    # -- broad mentions in a post ---------------------------------------------------------------

    def _broad_targets(self, c: Any, cid: int, text: str, sender: str, channel_name: str) -> dict[str, str]:
        """Who a post's @group, @role and @here mentions reach (`text` is live_text of the post),
        after checking the sender may use them; refused uses raise Forbidden and are audited."""
        from .store import Forbidden

        out: dict[str, str] = {}
        if "@" not in text:
            return out
        groups = [g for g in c.execute("SELECT * FROM mention_groups") if has_token(text, g["name"])]
        roles = [r for r in self._mention_roles(c) if has_token(text, r["name"])]
        here = has_token(text, HERE)
        for permission, used, what in (("mention.group", groups + roles, "@" + ", @".join(g["name"] for g in groups + roles)),
                                       ("mention.here", here, "@here")):
            if used and not self._allowed(c, sender, permission, cid):
                err = Forbidden(
                    f"you aren't allowed to use {what} in #{channel_name}. "
                    "Nothing was posted. Mention the people you need by name instead.", permission)
                # Written by the caller once this transaction has rolled back.
                err.audit = {"channel": cid, "permission": permission, "used": what}
                raise err
        for g in groups:
            for m in c.execute("SELECT participant_id FROM mention_group_members WHERE group_id = ?", (g["id"],)):
                out.setdefault(m["participant_id"], "group")
        for r in roles:
            for pid in r["members"]:
                out.setdefault(pid, "role")
        if here:
            now = time.time()
            for r in c.execute("SELECT * FROM participants WHERE kind = 'agent' AND archived_at IS NULL"):
                if self._is_online(r, now):
                    out.setdefault(r["id"], HERE)
        out.pop(sender, None)
        return out
