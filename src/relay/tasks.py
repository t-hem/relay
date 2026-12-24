"""The activity board: what each agent is doing, on which resources, across applications and hosts.

A task (shown as T<id>) has an owner, an optional lead and collaborators, an action, the
resources it touches (a repository path, branch, host, port, GPU, test environment, service...),
a state and an optional blocker. Edits carry the revision they were based on, so nobody
overwrites a newer update. Two open tasks naming the same resource are reported as an overlap
on both, with a suggestion to DM the other owner; neither is blocked.

Tasks are never closed because a terminal exited: an open task whose owner is offline is shown
as stale, and its owner is asked about it when it comes back.

Private tasks are seen only by their owner, lead, collaborators, creator and Thomas.
Permissions: task.manage_own (tasks you own or collaborate on), task.manage_team (tasks you
lead, or creating one for someone else, which makes you its lead).
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import agentview
from .identity import agent_name

OPEN = ("active", "waiting", "blocked")
FINISHED = ("done", "abandoned")
STATES = OPEN + FINISHED
STALE_NOTICE_AFTER = 1800  # seconds without an update before a returning owner is asked
ACTION_MAX, TEXT_MAX, RESOURCES_MAX, REFS_MAX = 200, 500, 20, 20


def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def _norm(resource: str) -> str:
    return " ".join(resource.lower().split()).rstrip("/")


class TasksMixin:
    """Mixed into Store."""

    # -- reading --------------------------------------------------------------------------------

    def _task_visible(self, c: Any, row: Any, viewer: str, collaborators: list[str]) -> bool:
        from .store import HUMAN_ID

        return (not row["private"] or viewer == HUMAN_ID
                or viewer in (row["owner_id"], row["lead_id"], row["created_by"]) or viewer in collaborators)

    def _collaborators(self, c: Any, tid: int) -> list[str]:
        return [r["participant_id"] for r in c.execute(
            "SELECT participant_id FROM task_collaborators WHERE task_id = ? ORDER BY participant_id", (tid,))]

    def _task_dict(self, c: Any, row: Any, viewer: str, open_rows: list[Any] | None = None) -> dict[str, Any]:
        from .store import HUMAN_ID

        collaborators = self._collaborators(c, row["id"])
        resources = json.loads(row["resources"])
        owner = c.execute("SELECT * FROM participants WHERE id = ?", (row["owner_id"],)).fetchone()
        stale = row["state"] in OPEN and owner is not None and not self._is_online(owner, time.time())
        overlaps = []
        if row["state"] in OPEN and resources:
            mine = {_norm(r): r for r in resources}
            others = open_rows if open_rows is not None else c.execute(
                f"SELECT * FROM tasks WHERE state IN ({','.join('?' * len(OPEN))}) AND id != ?", (*OPEN, row["id"])).fetchall()
            for o in others:
                if o["id"] == row["id"] or o["owner_id"] == row["owner_id"]:
                    continue
                if not self._task_visible(c, o, viewer, self._collaborators(c, o["id"])):
                    continue
                for r in json.loads(o["resources"]):
                    if _norm(r) in mine:
                        overlaps.append({"task": f"T{o['id']}", "owner_id": o["owner_id"],
                                         "owner": self._name_of(c, o["owner_id"]), "resource": mine[_norm(r)],
                                         "suggestion": f"check whether your work really conflicts; if it does, DM {o['owner_id']} first"})
        manage = viewer == HUMAN_ID or self._can_manage_task(c, viewer, row, collaborators)
        return {
            "id": row["id"], "ref": f"T{row['id']}", "application": row["application"] or None,
            "scope": row["scope"] or None, "action": row["action"],
            "owner_id": row["owner_id"], "owner": self._name_of(c, row["owner_id"]),
            "lead_id": row["lead_id"], "collaborators": collaborators, "resources": resources,
            "state": row["state"], "blocker": (row["blocker"] or None) if row["state"] in OPEN else None,
            "note": (row["blocker"] or None) if row["state"] in FINISHED else None, "refs": json.loads(row["refs"]),
            "private": bool(row["private"]), "revision": row["revision"],
            "created_by": row["created_by"], "created_at": row["created_at"], "updated_at": row["updated_at"],
            "finished_at": row["finished_at"], "stale": stale, "overlaps": overlaps,
            "permitted": ["update", "finish"] if manage and row["state"] in OPEN else ["update"] if manage else [],
        }

    def _name_of(self, c: Any, pid: str | None) -> str | None:
        if pid is None:
            return None
        row = c.execute("SELECT * FROM participants WHERE id = ?", (pid,)).fetchone()
        return (row["username"] or agent_name(row)) if row is not None else pid

    def list_tasks(self, viewer: str, mine: bool = False, application: str | None = None,
                   state: str | None = None, resource: str | None = None, include_finished: bool = False,
                   limit: int = 100) -> list[dict[str, Any]]:
        """Open tasks (and with include_finished, done and abandoned ones too) the viewer may see,
        most recently updated first."""
        with self.tx() as c:
            rows = c.execute("SELECT * FROM tasks ORDER BY updated_at DESC").fetchall()
            open_rows = [r for r in rows if r["state"] in OPEN]
            out = []
            for r in rows:
                if not include_finished and state is None and r["state"] in FINISHED:
                    continue
                if state is not None and r["state"] != state:
                    continue
                collaborators = self._collaborators(c, r["id"])
                if not self._task_visible(c, r, viewer, collaborators):
                    continue
                if mine and viewer not in (r["owner_id"], r["lead_id"]) and viewer not in collaborators:
                    continue
                if application and (r["application"] or "").lower() != application.lower():
                    continue
                if resource and not any(_norm(resource) in _norm(x) for x in json.loads(r["resources"])):
                    continue
                out.append(self._task_dict(c, r, viewer, open_rows))
                if len(out) >= max(1, min(limit, 500)):
                    break
            return out

    def get_task(self, viewer: str, ref: int | str) -> dict[str, Any]:
        with self.tx() as c:
            return self._task_dict(c, self._task_row(c, ref, viewer), viewer)

    def _task_row(self, c: Any, ref: int | str, viewer: str) -> Any:
        from .store import NotFound

        try:
            tid = int(str(ref).strip().lstrip("Tt"))
        except ValueError:
            raise NotFound(f"no task {ref!r}") from None
        row = c.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        if row is None or not self._task_visible(c, row, viewer, self._collaborators(c, tid)):
            raise NotFound(f"no task T{tid}")
        return row

    # -- writing --------------------------------------------------------------------------------

    def _can_manage_task(self, c: Any, actor: str, row: Any, collaborators: list[str]) -> bool:
        from .store import HUMAN_ID

        if actor == HUMAN_ID:
            return True
        if (actor == row["owner_id"] or actor in collaborators) and self._allowed(c, actor, "task.manage_own"):
            return True
        return actor == row["lead_id"] and self._allowed(c, actor, "task.manage_team")

    def _fields(self, c: Any, fields: dict[str, Any]) -> dict[str, Any]:
        from .store import NotFound, RelayError

        out: dict[str, Any] = {}
        for key in ("application", "scope", "blocker"):
            if key in fields and fields[key] is not None:
                out[key] = _clean(fields[key], TEXT_MAX if key != "application" else 80)
        if fields.get("action") is not None:
            out["action"] = _clean(fields["action"], ACTION_MAX)
            if not out["action"]:
                raise RelayError("a task needs an action: what is being done")
        if fields.get("state") is not None:
            if fields["state"] not in OPEN:
                raise RelayError(f"state is one of {', '.join(OPEN)} (finish a task with finish_task)")
            out["state"] = fields["state"]
        for key, limit in (("resources", RESOURCES_MAX), ("refs", REFS_MAX)):
            if fields.get(key) is not None:
                items = [_clean(x, 200) for x in fields[key] if _clean(x, 200)]
                out[key] = json.dumps(list(dict.fromkeys(items))[:limit])
        if fields.get("private") is not None:
            out["private"] = 1 if fields["private"] else 0
        if fields.get("collaborators") is not None:
            people = list(dict.fromkeys(fields["collaborators"]))
            known = {r["id"] for r in c.execute(
                f"SELECT id FROM participants WHERE id IN ({','.join('?' * len(people))})", people)} if people else set()
            if missing := [p for p in people if p not in known]:
                raise NotFound(f"no participant {missing[0]!r}")
            out["collaborators"] = people
        return out

    def create_task(self, actor: str, action: str, owner_id: str | None = None, **fields: Any) -> dict[str, Any]:
        from .store import HUMAN_ID, NotFound

        owner_id = owner_id or actor
        with self.tx() as c:
            if c.execute("SELECT 1 FROM participants WHERE id = ?", (owner_id,)).fetchone() is None:
                raise NotFound(f"no participant {owner_id!r}")
            lead = fields.pop("lead_id", None)
            if actor != HUMAN_ID:
                if owner_id == actor:
                    self._require(c, actor, "task.manage_own", what="creating a task")
                else:
                    self._require(c, actor, "task.manage_team", what="creating a task for someone else")
                    lead = actor
            f = self._fields(c, {**fields, "action": action})
            now = time.time()
            cur = c.execute(
                "INSERT INTO tasks (application, scope, owner_id, lead_id, action, resources, state, blocker, refs,"
                " private, revision, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (f.get("application", ""), f.get("scope", ""), owner_id, lead, f["action"], f.get("resources", "[]"),
                 f.get("state", "active"), f.get("blocker", ""), f.get("refs", "[]"), f.get("private", 0), actor, now, now))
            tid = cur.lastrowid
            c.executemany("INSERT INTO task_collaborators (task_id, participant_id) VALUES (?, ?)",
                          [(tid, p) for p in f.get("collaborators", []) if p != owner_id])
            out = self._task_dict(c, c.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone(), actor)
        self._emit("tasks", {"id": tid})
        return out

    def update_task(self, actor: str, ref: int | str, revision: int, **fields: Any) -> dict[str, Any]:
        """Change a task, based on `revision` (the one you read). An older revision is refused with
        what changed since, so the caller can merge and retry."""
        from .store import Conflict, Forbidden

        with self.tx() as c:
            row = self._task_row(c, ref, actor)
            if not self._can_manage_task(c, actor, row, self._collaborators(c, row["id"])):
                raise Forbidden(f"T{row['id']} belongs to {self._name_of(c, row['owner_id'])}; only its owner, "
                                "collaborators, its lead or Thomas can change it", "task.manage_own")
            if revision != row["revision"]:
                current = self._task_dict(c, row, actor)
                raise Conflict(f"T{row['id']} changed since revision {revision}; it is now at revision {row['revision']}"
                               f" (state {row['state']}, updated by its owner or lead). Read it again with get_task, then"
                               " retry with the new revision.", current)
            f = self._fields(c, fields)
            collaborators = f.pop("collaborators", None)
            if f:
                sets = ", ".join(f"{k} = ?" for k in f)
                c.execute(f"UPDATE tasks SET {sets}, revision = revision + 1, updated_at = ? WHERE id = ?",
                          (*f.values(), time.time(), row["id"]))
            elif collaborators is None:
                c.execute("UPDATE tasks SET revision = revision + 1, updated_at = ? WHERE id = ?", (time.time(), row["id"]))
            if collaborators is not None:
                c.execute("DELETE FROM task_collaborators WHERE task_id = ?", (row["id"],))
                c.executemany("INSERT INTO task_collaborators (task_id, participant_id) VALUES (?, ?)",
                              [(row["id"], p) for p in collaborators if p != row["owner_id"]])
                if not f:
                    c.execute("UPDATE tasks SET revision = revision + 1, updated_at = ? WHERE id = ?", (time.time(), row["id"]))
            out = self._task_dict(c, c.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone(), actor)
        self._emit("tasks", {"id": out["id"]})
        return out

    def finish_task(self, actor: str, ref: int | str, outcome: str = "done", note: str = "") -> dict[str, Any]:
        """Mark a task done or abandoned. It stays on the board's history. It stops nobody."""
        from .store import Forbidden, RelayError

        if outcome not in FINISHED:
            raise RelayError("outcome is done or abandoned")
        with self.tx() as c:
            row = self._task_row(c, ref, actor)
            if not self._can_manage_task(c, actor, row, self._collaborators(c, row["id"])):
                raise Forbidden(f"T{row['id']} belongs to {self._name_of(c, row['owner_id'])}", "task.manage_own")
            if row["state"] in FINISHED:
                raise RelayError(f"T{row['id']} is already {row['state']}")
            now = time.time()
            c.execute("UPDATE tasks SET state = ?, blocker = ?, finished_at = ?, updated_at = ?, revision = revision + 1"
                      " WHERE id = ?", (outcome, _clean(note, TEXT_MAX), now, now, row["id"]))
            out = self._task_dict(c, c.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone(), actor)
        self._emit("tasks", {"id": out["id"]})
        return out

    def stale_task_note(self, c: Any, pid: str) -> str | None:
        """For a returning agent: its open tasks not updated for a while."""
        rows = c.execute(
            f"SELECT * FROM tasks WHERE owner_id = ? AND state IN ({','.join('?' * len(OPEN))}) AND updated_at < ?"
            " ORDER BY id", (pid, *OPEN, time.time() - STALE_NOTICE_AFTER)).fetchall()
        if not rows:
            return None
        if self.text_format == "json":
            from . import agentjson

            return agentjson.stale_tasks(self, pid, rows)
        items = "\n".join(f"- T{r['id']} · {r['action'][:60]} · {r['state']}" for r in rows[:5])
        more = f"\n- {len(rows) - 5} more" if len(rows) > 5 else ""
        harness = c.execute("SELECT harness FROM participants WHERE id = ?", (pid,)).fetchone()["harness"]
        return "## Tasks you haven't updated for a while\n\n" + items + more + agentview.tools(
            "\n\nIf any of these changed while you were away, use {tool:update_task} or {tool:finish_task}.", harness)
