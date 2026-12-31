"""Roles, permissions and channel overrides.

Evaluation, for one participant, one permission and optionally one channel:
1. The operator is allowed everything.
2. Hard restrictions: an archived participant is allowed nothing.
3. In a channel, for channel-scoped permissions: what the channel sets for the participant itself,
   then what it sets for the participant's roles, the topmost role first.
4. What the participant's roles themselves say, the topmost first.
5. Anything still open is denied.
The first of these that says allow or deny decides; "inherit" passes on to the next. The operator orders the
roles in the web page. Every agent has `everyone`, which is always the last; apps (kind 'app') have
only the roles they are given.

A role grants authority; a mention group (mentions.py) never does. Team operations add an
ownership check on top of their permission (teams.py).
"""

from __future__ import annotations

import json
import time
from typing import Any

from .config import HUMAN_ID, OPERATOR

EVERYONE = "everyone"
LEAD = "lead"
APP = "app"

# key: (group, plain-language consequence, channel-scoped)
PERMISSIONS: dict[str, tuple[str, str, bool]] = {
    "channel.view": ("channels", "See the channel, read its history and receive its posts", True),
    "channel.post": ("channels", "Post in the channel", True),
    "channel.create": ("channels", "Create new channels", False),
    "channel.manage": ("channels", "Rename, set the topic of, archive and change settings of channels they created", True),
    "dm.send": ("messages", "Send direct messages", False),
    "mention.user": ("messages", "@mention one participant by name", True),
    "mention.group": ("messages", "@mention a mention group or a role, waking each of its members", True),
    "mention.here": ("messages", "Use @here, waking everyone online who can see the channel", True),
    "task.manage_own": ("tasks", "Create and update their own activities", False),
    "task.manage_team": ("tasks", "Create and update activities for their team", False),
    "team.view": ("teams", "List their own team's members", False),
    "team.spawn": ("teams", "Start new teammates for their own team", False),
    "team.resume": ("teams", "Bring back stopped teammates of their own team", False),
    "team.stop": ("teams", "Stop their own team's teammates", False),
}
# Until the operator orders them: lead, their own roles, app. `everyone` stays last.
ROLE_ORDER = f"roles.id = '{EVERYONE}', roles.position, roles.id = '{APP}', roles.id != '{LEAD}', roles.id"
GROUPS = ("messages", "channels", "teams", "tasks")

BUILTIN_ROLES: dict[str, tuple[str, list[str]]] = {
    EVERYONE: ("Every agent", ["channel.view", "channel.post", "dm.send", "mention.user",
                               "task.manage_own", "team.view"]),
    APP: ("Registered apps: what they could do before roles existed", ["channel.view", "channel.post", "dm.send",
                                                                        "mention.user"]),
    LEAD: ("Lead developer: manages its own team", ["channel.create", "channel.manage", "mention.group",
                                                    "task.manage_team", "team.view", "team.spawn",
                                                    "team.resume", "team.stop"]),
}


class PermissionsMixin:
    """Mixed into Store; uses its tx(), _emit() and error types."""

    # -- setup ----------------------------------------------------------------------------------

    def _seed_roles(self, c: Any) -> None:
        """Built-in roles, once: after that their grants are the operator's to change. The first time,
        apps that already exist get the app role, so they keep what they could do."""
        first = c.execute("SELECT 1 FROM roles LIMIT 1").fetchone() is None
        for rid, (description, grants) in BUILTIN_ROLES.items():
            if c.execute("SELECT 1 FROM roles WHERE id = ?", (rid,)).fetchone() is None:
                c.execute("INSERT INTO roles (id, description, builtin, created_at) VALUES (?, ?, 1, ?)",
                          (rid, description, time.time()))
                c.executemany("INSERT OR IGNORE INTO role_grants (role_id, permission) VALUES (?, ?)",
                              [(rid, g) for g in grants])
        if first:
            c.execute("INSERT OR IGNORE INTO participant_roles (participant_id, role_id)"
                      " SELECT id, ? FROM participants WHERE kind = 'app'", (APP,))

    # -- evaluation -----------------------------------------------------------------------------

    def _roles_of(self, c: Any, row: Any) -> list[str]:
        """The participant's roles, the one that counts most first."""
        roles = [r["role_id"] for r in c.execute(
            f"SELECT role_id FROM participant_roles JOIN roles ON roles.id = role_id WHERE participant_id = ? ORDER BY {ROLE_ORDER}", (row["id"],))]
        if row["kind"] == "agent" and EVERYONE not in roles:
            roles.append(EVERYONE)
        return roles

    def _allowed(self, c: Any, pid: str, permission: str, cid: int | None = None) -> bool:
        return self._explain(c, pid, permission, cid)["allowed"]

    def _explain(self, c: Any, pid: str, permission: str, cid: int | None = None) -> dict[str, Any]:
        """The decision and where it came from, for the UI and for error messages."""

        if permission not in PERMISSIONS:
            raise KeyError(permission)
        if pid == HUMAN_ID:
            return {"allowed": True, "source": "operator"}
        row = c.execute("SELECT * FROM participants WHERE id = ?", (pid,)).fetchone()
        if row is None or row["archived_at"] is not None:
            return {"allowed": False, "source": "archived" if row is not None else "unknown participant"}
        if permission in ("team.spawn", "team.resume", "team.stop") and self._is_teammate(c, pid):
            return {"allowed": False, "source": "teammates can't run teams of their own"}
        roles = self._roles_of(c, row)
        if cid is not None and PERMISSIONS[permission][2]:
            here = {(o["subject_kind"], o["subject_id"]): o["effect"] for o in c.execute(
                "SELECT subject_kind, subject_id, effect FROM channel_overrides WHERE conversation_id = ? AND permission = ?", (cid, permission))}
            for kind, who in (("participant", pid), *(("role", r) for r in roles)):
                if effect := here.get((kind, who)):
                    return {"allowed": effect == "allow", "source": f"channel override: {effect} for {kind} {who}"}
        said = {r["role_id"]: r["effect"] for r in c.execute("SELECT role_id, effect FROM role_grants WHERE permission = ?", (permission,))}
        for role in roles:
            if effect := said.get(role):
                return {"allowed": effect == "allow", "source": f"role {role}" + ("" if effect == "allow" else " denies it")}
        return {"allowed": False, "source": "no role allows it"}

    def _require(self, c: Any, pid: str, permission: str, cid: int | None = None, what: str = "") -> None:
        from .store import Forbidden

        decision = self._explain(c, pid, permission, cid)
        if not decision["allowed"]:
            raise Forbidden(f"{what or 'that'} isn't allowed for you here. Ask {OPERATOR} if you need it", permission)

    def _require_manage(self, c: Any, actor: str, row: Any) -> None:
        """channel.manage, and for anyone but the operator, only on channels they created."""
        from .store import Forbidden

        self._require(c, actor, "channel.manage", row["id"], what=f"changing #{row['name']}")
        if actor != HUMAN_ID and row["created_by"] != actor:
            raise Forbidden(f"only #{row['name']}'s creator or {OPERATOR} can change it", "channel.manage")

    def effective_permissions(self, pid: str, channel: str | int | None = None) -> dict[str, Any]:
        with self.tx() as c:
            cid = self._channel_row(c, channel)["id"] if channel is not None else None
            row = c.execute("SELECT * FROM participants WHERE id = ?", (pid,)).fetchone()
            roles = self._roles_of(c, row) if row is not None else []
            return {
                "participant_id": pid, "channel_id": cid, "roles": roles,
                "permissions": {k: self._explain(c, pid, k, cid) for k in PERMISSIONS},
            }

    def can_view_channel_ids(self, c: Any, pid: str) -> set[int]:
        return {r["id"] for r in c.execute("SELECT id FROM conversations WHERE kind = 'channel'")
                if self._allowed(c, pid, "channel.view", r["id"])}

    def channel_viewers(self) -> dict[int, list[str]]:
        """Who can see each channel, for the web page's list beside it. Archived agents can see none."""
        with self.tx() as c:
            people = [r["id"] for r in c.execute("SELECT id FROM participants WHERE archived_at IS NULL ORDER BY id")]
            return {r["id"]: [p for p in people if self._allowed(c, p, "channel.view", r["id"])]
                    for r in c.execute("SELECT id FROM conversations WHERE kind = 'channel'")}

    # -- roles ----------------------------------------------------------------------------------

    def roles_by_participant(self) -> dict[str, list[str]]:
        """The roles given to each participant that has any, the one that counts most first. Everyone's isn't named."""
        out: dict[str, list[str]] = {}
        for r in self._all("SELECT participant_id, role_id FROM participant_roles JOIN roles ON roles.id = role_id"
                           f" WHERE role_id != ? ORDER BY {ROLE_ORDER}", (EVERYONE,)):
            out.setdefault(r["participant_id"], []).append(r["role_id"])
        return out

    def list_roles(self) -> list[dict[str, Any]]:
        """The one that counts most first."""
        with self.tx() as c:
            out = []
            for r in c.execute(f"SELECT * FROM roles ORDER BY {ROLE_ORDER}"):
                said = {g["permission"]: g["effect"] for g in c.execute(
                    "SELECT permission, effect FROM role_grants WHERE role_id = ? ORDER BY permission", (r["id"],))}
                out.append({
                    "id": r["id"], "description": r["description"], "builtin": bool(r["builtin"]),
                    "grants": [k for k, effect in said.items() if effect == "allow"],
                    "denies": [k for k, effect in said.items() if effect == "deny"],
                    "members": ("all agents" if r["id"] == EVERYONE else sorted(m["participant_id"] for m in c.execute(
                        "SELECT participant_id FROM participant_roles WHERE role_id = ?", (r["id"],)))),
                })
            return out

    def permission_catalog(self) -> list[dict[str, Any]]:
        return [{"key": k, "group": g, "consequence": text, "channel_scoped": scoped}
                for k, (g, text, scoped) in PERMISSIONS.items()]

    def save_role(self, rid: str, description: str, grants: list[str], actor: str, denies: list[str] | None = None) -> dict[str, Any]:
        """What a role allows (`grants`) and denies; it inherits the rest. A new one goes last, above `everyone`."""
        from .identity import HANDLE
        from .mentions import HERE
        from .store import RelayError

        rid = rid.strip().lower()
        if not HANDLE.match(rid):
            raise RelayError("a role ID is 2-24 letters, digits, _ or -")
        denies = denies or []
        unknown = [g for g in [*grants, *denies] if g not in PERMISSIONS]
        if unknown:
            raise RelayError(f"no permission {unknown[0]!r}")
        if both := set(grants) & set(denies):
            raise RelayError(f"{min(both)} can't be both allowed and denied")
        after = {**dict.fromkeys(grants, "allow"), **dict.fromkeys(denies, "deny")}
        with self.tx() as c:
            before = {g["permission"]: g["effect"] for g in c.execute("SELECT permission, effect FROM role_grants WHERE role_id = ?", (rid,))}
            if c.execute("SELECT 1 FROM roles WHERE id = ?", (rid,)).fetchone() is None:
                # @role mentions it, so its name can't also be someone's.
                if rid in (HERE, HUMAN_ID) or c.execute("SELECT 1 FROM handles WHERE handle_lower = ?", (rid,)).fetchone():
                    raise RelayError(f"@{rid} already means a participant, a group or @here; choose another name for the role")
                c.execute("INSERT INTO roles (id, description, builtin, created_at, position)"
                          " VALUES (?, ?, 0, ?, (SELECT MAX(position) + 1 FROM roles))",
                          (rid, description.strip(), time.time()))
            else:
                c.execute("UPDATE roles SET description = ? WHERE id = ?", (description.strip(), rid))
            c.execute("DELETE FROM role_grants WHERE role_id = ?", (rid,))
            c.executemany("INSERT INTO role_grants (role_id, permission, effect) VALUES (?, ?, ?)", [(rid, k, effect) for k, effect in after.items()])
            self._audit(c, actor, "role.saved", {"role": rid, "before": before, "after": after})
        self._emit("participants", {})
        return next(r for r in self.list_roles() if r["id"] == rid)

    def order_roles(self, ids: list[str], actor: str) -> list[dict[str, Any]]:
        """The operator's order, the one that counts most first. One left out (made meanwhile) goes after the ones named."""
        from .store import NotFound

        with self.tx() as c:
            now = [r["id"] for r in c.execute(f"SELECT id FROM roles ORDER BY {ROLE_ORDER}")]
            ids = [i for i in dict.fromkeys(ids) if i != EVERYONE]
            if missing := [i for i in ids if i not in now]:
                raise NotFound(f"no role {missing[0]!r}")
            order = ids + [i for i in now if i not in ids]
            c.executemany("UPDATE roles SET position = ? WHERE id = ?", [(n, i) for n, i in enumerate(order)])
            self._audit(c, actor, "role.ordered", {"before": now, "after": order})
        self._emit("participants", {})
        return self.list_roles()

    def delete_role(self, rid: str, actor: str) -> None:
        from .store import NotFound, RelayError

        with self.tx() as c:
            row = c.execute("SELECT * FROM roles WHERE id = ?", (rid,)).fetchone()
            if row is None:
                raise NotFound(f"no role {rid!r}")
            if row["builtin"]:
                raise RelayError(f"{rid} is built in and can't be deleted")
            for table, col in (("role_grants", "role_id"), ("participant_roles", "role_id")):
                c.execute(f"DELETE FROM {table} WHERE {col} = ?", (rid,))
            c.execute("DELETE FROM channel_overrides WHERE subject_kind = 'role' AND subject_id = ?", (rid,))
            c.execute("DELETE FROM roles WHERE id = ?", (rid,))
            self._audit(c, actor, "role.deleted", {"role": rid})
        self._emit("participants", {})

    def set_participant_roles(self, pid: str, roles: list[str], actor: str) -> dict[str, Any]:
        from .store import NotFound, RelayError

        roles = sorted(set(roles) - {EVERYONE})
        with self.tx() as c:
            if c.execute("SELECT 1 FROM participants WHERE id = ?", (pid,)).fetchone() is None:
                raise NotFound(f"no participant {pid!r}")
            known = {r["id"] for r in c.execute("SELECT id FROM roles")}
            if missing := [r for r in roles if r not in known]:
                raise RelayError(f"no role {missing[0]!r}")
            before = [r["role_id"] for r in c.execute("SELECT role_id FROM participant_roles WHERE participant_id = ?", (pid,))]
            c.execute("DELETE FROM participant_roles WHERE participant_id = ?", (pid,))
            c.executemany("INSERT INTO participant_roles (participant_id, role_id) VALUES (?, ?)", [(pid, r) for r in roles])
            self._audit(c, actor, "participant.roles", {"participant": pid, "before": sorted(before), "after": roles})
        self._emit("participants", {})
        return self.effective_permissions(pid)

    # -- channel overrides ----------------------------------------------------------------------

    def channel_overrides(self, ref: str | int) -> list[dict[str, Any]]:
        with self.tx() as c:
            cid = self._channel_row(c, ref)["id"]
            return [dict(r) for r in c.execute(
                "SELECT subject_kind, subject_id, permission, effect FROM channel_overrides WHERE conversation_id = ?"
                " ORDER BY subject_kind, subject_id, permission", (cid,))]

    def set_channel_override(self, ref: str | int, subject_kind: str, subject_id: str, permission: str,
                             effect: str, actor: str) -> list[dict[str, Any]]:
        """effect: allow, deny, or inherit (removes the override)."""
        from .store import NotFound, RelayError

        if subject_kind not in ("role", "participant"):
            raise RelayError("an override is for a role or a participant")
        if permission not in PERMISSIONS or not PERMISSIONS[permission][2]:
            raise RelayError(f"{permission!r} is not a channel permission")
        if effect not in ("allow", "deny", "inherit"):
            raise RelayError("effect is allow, deny or inherit")
        with self.tx() as c:
            cid = self._channel_row(c, ref)["id"]
            table = "roles" if subject_kind == "role" else "participants"
            if c.execute(f"SELECT 1 FROM {table} WHERE id = ?", (subject_id,)).fetchone() is None:
                raise NotFound(f"no {subject_kind} {subject_id!r}")
            c.execute("DELETE FROM channel_overrides WHERE conversation_id = ? AND subject_kind = ? AND subject_id = ?"
                      " AND permission = ?", (cid, subject_kind, subject_id, permission))
            if effect != "inherit":
                c.execute("INSERT INTO channel_overrides (conversation_id, subject_kind, subject_id, permission, effect)"
                          " VALUES (?, ?, ?, ?, ?)", (cid, subject_kind, subject_id, permission, effect))
            self._audit(c, actor, "channel.override", {"channel": cid, "subject": f"{subject_kind}:{subject_id}",
                                                       "permission": permission, "effect": effect})
        self._emit("channels", {"id": cid})
        return self.channel_overrides(cid)

    # -- audit ----------------------------------------------------------------------------------

    def _audit(self, c: Any, actor: str | None, action: str, detail: dict[str, Any]) -> None:
        c.execute("INSERT INTO audit_log (at, actor, action, detail) VALUES (?, ?, ?, ?)",
                  (time.time(), actor, action, json.dumps(detail)))

    def audit_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.tx() as c:
            return [{**dict(r), "detail": json.loads(r["detail"])} for r in c.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))]
