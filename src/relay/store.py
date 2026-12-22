"""Relay's domain logic: identities, binding, presence and messaging.

Everything here is synchronous and takes the database lock; the HTTP layer is a
thin wrapper around it.
"""

from __future__ import annotations

import json
import re
import secrets
import time
import functools
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .db import Database
from .identity import IdentityError, IdentityMixin, assignment_label, inherited_label
from .restore import RestoreMixin

DELIVERY_MODES = ("normal", "immediate")
# Names from before the two-mode design; old shims still send "passive".
LEGACY_DELIVERY = {"passive": "normal", "active": "normal"}
HUMAN_ID = "thomas"
# Only the first few ancestors count: the harness is the shim's parent or
# grandparent (behind a `uv run`), and the hook's parent, grandparent or
# great-grandparent (behind a shell and `uv run`). Matching further up would
# join unrelated sessions through a shared terminal or tmux server.
MAX_ANCESTOR_DEPTH = 4

# Hard limits on waking other agents (immediate DMs and mentions), per sender. Past
# them a message is downgraded to normal, never refused. Thomas is exempt.
IMMEDIATE_WINDOW = 600.0
IMMEDIATE_PER_PAIR = 4
IMMEDIATE_PER_SENDER = 12
# Harnesses whose plugin cannot start a turn on its own: only Switchboard can, through its
# follow-up delivery, so their listener runs only inside a Switchboard terminal.
NO_WAKE_HARNESSES = frozenset({"codex", "vibe"})
INBOX_SUFFIX = "; it waits in their inbox and they are told at their next action"
_WORD = re.compile(r"[\w-]")


class RelayError(Exception):
    status = 400


class NotFound(RelayError):
    status = 404


class Unauthorized(RelayError):
    status = 401


class RateLimited(RelayError):
    status = 429


Listener = Callable[[str, dict[str, Any]], None]


def _changes_presence(method: Callable[..., Any]) -> Callable[..., Any]:
    """Tell listeners (the web UI) that the participant list changed after `method` succeeds."""

    @functools.wraps(method)
    def wrapper(self: "Store", *args: Any, **kwargs: Any) -> Any:
        result = method(self, *args, **kwargs)
        self._emit("participants", {})
        return result

    return wrapper


@dataclass(frozen=True)
class Caller:
    participant_id: str | None
    shim_token: str | None = None


def _now() -> float:
    return time.time()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


# Harnesses that start several MCP server processes for one conversation (Vibe
# starts a new one now and then). A process of these runs one main conversation
# at a time, so every shim under it belongs to that conversation. Elsewhere a
# tie between shims stays ambiguous and nothing is bound.
MULTI_SHIM_HARNESSES = frozenset({"vibe"})
# Harnesses whose MCP servers run only while a tool is in use (Vibe), so a shim
# is no sign of life. Their hook leaves a process that calls session_heartbeat
# while the conversation is open, and a shim closing does not take them offline.
HOOK_PRESENCE_HARNESSES = frozenset({"vibe"})
# Harnesses whose conversation Relay also follows through Switchboard's report of
# what each terminal shows (Switchboard name -> Relay name).
#
# Codex 0.177.4 defers SessionStart until the first inference
# turn, including after /resume. Relying exclusively on that
# hook leaves restored sessions unidentified while idle.
#
# Monitoring open rollout files also fails because Codex
# retains handles to previously active conversations.
#
# Switchboard's app-server adapter exposes the active thread
# immediately, so we use that as our source of truth.
#
# Investigation: t-hem/Switchboard@d5dfefbf
SWITCHBOARD_CONVERSATIONS = {"codex": "codex"}


def common_harness_pid(hook_ancestors: list[int], shim_ancestors: list[int]) -> int | None:
    """The nearest process both lists descend from, within MAX_ANCESTOR_DEPTH of each."""
    shim_near = shim_ancestors[:MAX_ANCESTOR_DEPTH]
    for pid in hook_ancestors[:MAX_ANCESTOR_DEPTH]:
        if pid in shim_near:
            return pid
    return None


class Store(RestoreMixin, IdentityMixin):
    def __init__(self, db: Database, presence_timeout: float = 45.0, messages_per_minute: int = 20):
        self.db = db
        self.presence_timeout = presence_timeout
        self.messages_per_minute = messages_per_minute
        self._listeners: list[Listener] = []
        self._sb_conversations: dict[str, str] = {}  # Switchboard session -> conversation it showed
        self._ensure_defaults()

    # -- change notifications ----------------------------------------------

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """Call `listener(kind, data)` after each change; returns an unsubscribe function.
        Kinds: 'message' (data = the message) and 'participants' (data = {})."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                listener(kind, data)
            except Exception:  # a broken listener must not break a send
                pass

    # -- plumbing -----------------------------------------------------------

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        """Read one row. Every use of the shared connection must hold the lock."""
        with self.db.lock:
            return self.db.conn.execute(sql, params).fetchone()

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[Any]:
        with self.db.lock:
            return self.db.conn.execute(sql, params).fetchall()

    @contextmanager
    def tx(self) -> Iterator[Any]:
        with self.db.lock:
            c = self.db.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except BaseException:
                c.execute("ROLLBACK")
                raise
            c.execute("COMMIT")

    def _ensure_defaults(self) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO participants (id, kind, lifetime, description, created_at)"
                " VALUES (?, 'human', 'permanent', 'Thomas', ?)",
                (HUMAN_ID, _now()),
            )
            # Check first: INSERT OR IGNORE would still use up an AUTOINCREMENT ID on every start.
            if c.execute("SELECT 1 FROM conversations WHERE name = 'general'").fetchone() is None:
                c.execute(
                    "INSERT INTO conversations (kind, name, created_at) VALUES ('channel', 'general', ?)", (_now(),)
                )

    # -- participants -------------------------------------------------------

    def _is_online(self, row: Any, now: float) -> bool:
        if row["archived_at"] is not None or row["last_seen"] is None:
            return False
        return now - row["last_seen"] <= self.presence_timeout

    @staticmethod
    def display_name(row: Any) -> str:
        """"<username> - <assignment label>" when both exist, else whichever does, else
        description, model and ID so same-folder agents stay distinct. The label is
        Thomas's override, else a Switchboard title (his, the API's, the harness's).
        Host and ID are shown next to every name by the UI, so this stays bare."""
        label, _ = assignment_label(row)
        try:
            username = row["username"]
        except (KeyError, IndexError):
            username = None
        if username and label:
            return f"{username} - {label}"
        if username or label:
            return username or label
        model = f" ({row['model']})" if row["model"] else ""
        if row["kind"] != "agent":
            return row["description"] or row["id"]
        return f"{row['description'] or row['harness'] or 'agent'}{model} {row['id']}"

    def _describe(self, row: Any, now: float, keep: Any = None, hosts: dict[str, float] | None = None) -> dict[str, Any]:
        name = self.display_name(row)
        label, label_source = assignment_label(row)
        inherited, inherited_source = inherited_label(row)
        if row["archived_at"] is not None:
            status = "archived"
        else:
            status = "online" if self._is_online(row, now) else "offline"
        return {
            "id": row["id"],
            "display_name": name,
            "description": row["description"],
            "model": row["model"],
            "harness": row["harness"],
            "harness_profile": row["sb_agent"] or row["harness_profile"],
            "nickname": row["nickname"],
            "username": row["username"],
            "assignment_label": label,
            "assignment_label_source": label_source,
            "inherited_label": inherited,
            "inherited_label_source": inherited_source,
            "switchboard_session_id": row["sb_session_id"],
            "host": row["host"],
            "kind": row["kind"],
            "lifetime": row["lifetime"],
            "status": status,
            "keep_active": self._describe_keep_active(keep, hosts or {}, now),
        }

    def get_participant(self, participant_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM participants WHERE id = ?", (participant_id,))
        if row is None:
            raise NotFound(f"no participant {participant_id!r}")
        keep = self._one("SELECT * FROM keep_active WHERE participant_id = ? AND enabled = 1", (participant_id,))
        return self._describe(row, _now(), keep, self._host_seen())

    def list_participants(self, online_only: bool = False) -> list[dict[str, Any]]:
        now = _now()
        rows = self._all("SELECT * FROM participants ORDER BY created_at")
        keep, hosts = self._keep_active_rows(), self._host_seen()
        out = [self._describe(r, now, keep.get(r["id"]), hosts) for r in rows]
        if online_only:
            out = [p for p in out if p["status"] == "online"]
        return out

    @_changes_presence
    def update_profile(self, caller: Caller, description: str | None = None, model: str | None = None) -> dict[str, Any]:
        pid = self._require_bound(caller)
        with self.tx() as c:
            if description is not None:
                c.execute("UPDATE participants SET description = ? WHERE id = ?", (description.strip(), pid))
            if model is not None:
                c.execute("UPDATE participants SET model = ? WHERE id = ?", (model.strip(), pid))
        return self.get_participant(pid)

    @_changes_presence
    def register_app(self, app_key: str, description: str, model: str = "") -> dict[str, Any]:
        """Register (or re-register) a permanent app participant such as Lumi. Returns its token."""
        with self.tx() as c:
            row = c.execute("SELECT id, app_token FROM participants WHERE app_key = ?", (app_key,)).fetchone()
            if row:
                pid, token = row["id"], row["app_token"]
                c.execute("UPDATE participants SET description = ?, model = ? WHERE id = ?", (description, model, pid))
            else:
                pid, token = _new_id("app"), secrets.token_urlsafe(24)
                c.execute(
                    "INSERT INTO participants (id, kind, lifetime, description, model, app_key, app_token, created_at)"
                    " VALUES (?, 'app', 'permanent', ?, ?, ?, ?, ?)",
                    (pid, description, model, app_key, token, _now()),
                )
            self.reserve_app_handle(c, pid, app_key)
        return {"participant": self.get_participant(pid), "token": token}

    # -- authentication -----------------------------------------------------

    def authenticate(self, token: str | None) -> Caller:
        if not token:
            raise Unauthorized("missing bearer token")
        row = self._one("SELECT participant_id FROM shims WHERE token = ?", (token,))
        if row is not None:
            return Caller(participant_id=row["participant_id"], shim_token=token)
        row = self._one("SELECT id FROM participants WHERE app_token = ?", (token,))
        if row is not None:
            return Caller(participant_id=row["id"])
        raise Unauthorized("unknown token")

    def _require_bound(self, caller: Caller) -> str:
        if caller.participant_id is None:
            raise RelayError(
                "this MCP connection is not bound to a conversation yet: the Relay session-start hook "
                "has not reported for this harness process"
            )
        return caller.participant_id

    # -- harness binding ----------------------------------------------------

    @_changes_presence
    def register_shim(
        self, harness: str, host: str, ancestors: list[int], resume_participant_id: str | None = None
    ) -> dict[str, Any]:
        """Register a shim. `resume_participant_id` lets a shim whose registration was
        swept (laptop asleep, service restarted) reclaim the conversation it was bound to."""
        token = secrets.token_urlsafe(24)
        now = _now()
        with self.tx() as c:
            c.execute(
                "INSERT INTO shims (token, harness, host, ancestors, last_seen, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (token, harness, host, json.dumps(ancestors), now, now),
            )
            if resume_participant_id:
                row = c.execute(
                    "SELECT id FROM participants WHERE id = ? AND kind = 'agent' AND harness = ?",
                    (resume_participant_id, harness),
                ).fetchone()
                if row is not None:
                    self._attach(c, token, row["id"], now, None)
                    return {"token": token, "participant_id": row["id"]}
            # A hook may have reported before this shim started.
            pending = c.execute(
                "SELECT * FROM pending_bindings WHERE harness = ? AND host = ? ORDER BY id DESC",
                (harness, host),
            ).fetchall()
            for p in pending:
                if common_harness_pid(json.loads(p["ancestors"]), ancestors) is None:
                    continue
                if p["sticky"]:
                    # A later shim of a multi-shim harness joins the session, but only if
                    # its own parent is in the hook's chain: a shared terminal is not enough.
                    if ancestors and ancestors[0] in json.loads(p["ancestors"])[:MAX_ANCESTOR_DEPTH]:
                        self._attach(c, token, p["participant_id"], now, json.loads(p["ancestors"]))
                        break
                    continue
                # Only claim it if no other live shim matches this hook equally well.
                if self._find_shim(c, harness, host, json.loads(p["ancestors"])) == token:
                    self._attach(c, token, p["participant_id"], now, json.loads(p["ancestors"]))
                    c.execute("DELETE FROM pending_bindings WHERE id = ?", (p["id"],))
                break
        return {"token": token, "participant_id": self._shim_participant(token)}

    def _shim_ancestors(self, c: Any, token: str) -> list[int]:
        row = c.execute("SELECT ancestors FROM shims WHERE token = ?", (token,)).fetchone()
        return json.loads(row["ancestors"]) if row else []

    def _shim_participant(self, token: str) -> str | None:
        row = self._one("SELECT participant_id FROM shims WHERE token = ?", (token,))
        return row["participant_id"] if row else None

    def _attach(
        self, c: Any, token: str, participant_id: str, now: float, hook_ancestors: list[int] | None
    ) -> None:
        shim_row = c.execute("SELECT ancestors FROM shims WHERE token = ?", (token,)).fetchone()
        shim_ancestors = json.loads(shim_row["ancestors"]) if shim_row else []
        if hook_ancestors:
            harness_pid = common_harness_pid(hook_ancestors, shim_ancestors)
        else:  # reclaimed after a sweep: the shim's parent is the harness
            harness_pid = shim_ancestors[0] if shim_ancestors else None
        c.execute("UPDATE shims SET harness_pid = ? WHERE token = ?", (harness_pid, token))
        # An in-process /clear, /resume or fork moves the shim to another conversation:
        # the one it leaves goes offline.
        prev = c.execute("SELECT participant_id FROM shims WHERE token = ?", (token,)).fetchone()
        if prev and prev["participant_id"] and prev["participant_id"] != participant_id:
            c.execute("UPDATE participants SET last_seen = NULL WHERE id = ?", (prev["participant_id"],))
        c.execute("UPDATE shims SET participant_id = ? WHERE token = ?", (participant_id, token))
        c.execute("UPDATE participants SET last_seen = ? WHERE id = ?", (now, participant_id))

    @_changes_presence
    def session_start(
        self,
        harness: str,
        host: str,
        session_id: str,
        source: str,
        ancestors: list[int],
        cwd: str = "",
        model: str = "",
        parent_session_id: str | None = None,
        profile: str = "",
        delivery_modes: list[str] | None = None,
        tools_revision: int = 0,
    ) -> dict[str, Any]:
        """Handle a harness session-start hook.

        The same (harness, session_id) always maps to the same participant, so
        resume, compaction and restarts keep the identity. A fork or a cleared
        conversation arrives with a new session ID and gets a new identity.
        """
        now = _now()
        with self.tx() as c:
            row = c.execute(
                "SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?",
                (harness, session_id),
            ).fetchone()
            created = row is None
            if created:
                pid = _new_id("agt")
                default_desc = cwd.rstrip("/").rsplit("/", 1)[-1] if cwd else f"{harness} session"
                c.execute(
                    "INSERT INTO participants (id, kind, lifetime, description, model, harness, host, created_at)"
                    " VALUES (?, 'agent', 'temporary', ?, ?, ?, ?, ?)",
                    (pid, default_desc, model, harness, host, now),
                )
                c.execute(
                    "INSERT INTO harness_sessions (harness, session_id, participant_id, parent_session_id, cwd, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (harness, session_id, pid, parent_session_id, cwd, now),
                )
            else:
                pid = row["participant_id"]
                c.execute("UPDATE participants SET host = ?, archived_at = NULL WHERE id = ?", (host, pid))
                if model:
                    c.execute("UPDATE participants SET model = ? WHERE id = ?", (model, pid))
            c.execute(
                "UPDATE harness_sessions SET ended_at = NULL WHERE harness = ? AND session_id = ?",
                (harness, session_id),
            )
            if harness in HOOK_PRESENCE_HARNESSES:
                c.execute("UPDATE participants SET last_seen = ? WHERE id = ?", (now, pid))
            c.execute("UPDATE participants SET hook_ancestors = ? WHERE id = ?", (json.dumps(ancestors), pid))
            modes = ",".join(m for m in (delivery_modes or []) if m == "immediate")
            c.execute(
                "UPDATE participants SET harness_profile = ?, delivery_modes = ?, tools_revision = ? WHERE id = ?",
                (profile, modes, tools_revision, pid),
            )

            if harness in MULTI_SHIM_HARNESSES:
                near = ancestors[:MAX_ANCESTOR_DEPTH]
                tokens = [
                    t for t in self._find_shims(c, harness, host, ancestors)
                    if (a := self._shim_ancestors(c, t)) and a[0] in near  # a child of this process
                ]
                for token in tokens:
                    self._attach(c, token, pid, now, ancestors)
                # This process now runs this conversation: forget what it ran before.
                for old in c.execute(
                    "SELECT id, ancestors FROM pending_bindings WHERE harness = ? AND host = ? AND sticky = 1",
                    (harness, host),
                ).fetchall():
                    if common_harness_pid(json.loads(old["ancestors"]), ancestors) is not None:
                        c.execute("DELETE FROM pending_bindings WHERE id = ?", (old["id"],))
                c.execute(
                    "INSERT INTO pending_bindings (harness, host, ancestors, participant_id, created_at, sticky)"
                    " VALUES (?, ?, ?, ?, ?, 1)",
                    (harness, host, json.dumps(ancestors), pid, now),
                )
                bound = bool(tokens)
            else:
                shim = self._find_shim(c, harness, host, ancestors)
                if shim is not None:
                    self._attach(c, shim, pid, now, ancestors)
                else:
                    c.execute(
                        "INSERT INTO pending_bindings (harness, host, ancestors, participant_id, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (harness, host, json.dumps(ancestors), pid, now),
                    )
                bound = shim is not None
        return {"participant_id": pid, "created": created, "source": source, "bound": bound}

    def _find_shim(self, c: Any, harness: str, host: str, ancestors: list[int]) -> str | None:
        """The one live shim sharing the hook's nearest ancestor, or None.

        If several shims tie, refuse to guess: binding the wrong conversation
        would let one agent read another's inbox.
        """
        best = self._find_shims(c, harness, host, ancestors)
        return best[0] if len(best) == 1 else None

    def _find_shims(self, c: Any, harness: str, host: str, ancestors: list[int]) -> list[str]:
        """Every live shim sharing the hook's nearest ancestor (all under the same process)."""
        cutoff = _now() - self.presence_timeout
        rows = c.execute(
            "SELECT token, ancestors FROM shims WHERE harness = ? AND host = ? AND last_seen >= ?",
            (harness, host, cutoff),
        ).fetchall()
        hook_near = ancestors[:MAX_ANCESTOR_DEPTH]
        best_rank, best = len(hook_near), []
        for r in rows:
            pid = common_harness_pid(ancestors, json.loads(r["ancestors"]))
            if pid is None:
                continue
            rank = hook_near.index(pid)
            if rank < best_rank:
                best_rank, best = rank, [r["token"]]
            elif rank == best_rank:
                best.append(r["token"])
        return best

    @_changes_presence
    def session_end(
        self, harness: str, session_id: str, reason: str = "", had_activity: bool | None = None
    ) -> dict[str, Any]:
        """Mark a conversation offline when its harness session ends.

        `had_activity` is the plugin's verdict on whether anything happened in the
        harness (for Claude Code: a transcript was written). A conversation that did
        nothing there and never touched Relay, such as one opened only to /resume
        another, is archived. If it ever comes back, session_start un-archives it.
        """
        archived = False
        with self.tx() as c:
            row = c.execute(
                "SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?",
                (harness, session_id),
            ).fetchone()
            if row is None:
                return {"archived": False}
            pid = row["participant_id"]
            c.execute(
                "UPDATE harness_sessions SET ended_at = ? WHERE harness = ? AND session_id = ?",
                (_now(), harness, session_id),
            )
            c.execute("DELETE FROM pending_bindings WHERE participant_id = ?", (pid,))
            c.execute("UPDATE shims SET participant_id = NULL WHERE participant_id = ?", (pid,))
            c.execute(
                "UPDATE participants SET last_seen = NULL, wake_listener_at = NULL, wake_outstanding = 0 WHERE id = ?",
                (pid,),
            )
            c.execute("UPDATE wakes SET state = 'dropped' WHERE participant_id = ? AND state = 'pending'", (pid,))
            if had_activity is False and not self._has_relay_activity(c, pid):
                c.execute(
                    "UPDATE participants SET archived_at = ? WHERE id = ? AND lifetime = 'temporary'",
                    (_now(), pid),
                )
                archived = True
        return {"archived": archived}

    def _has_relay_activity(self, c: Any, pid: str) -> bool:
        sent = c.execute("SELECT 1 FROM messages WHERE sender_id = ? LIMIT 1", (pid,)).fetchone()
        member = c.execute("SELECT 1 FROM conversation_members WHERE participant_id = ? LIMIT 1", (pid,)).fetchone()
        return sent is not None or member is not None

    def heartbeat(self, caller: Caller) -> dict[str, Any]:
        now = _now()
        came_online = False
        with self.tx() as c:
            if caller.shim_token:
                c.execute("UPDATE shims SET last_seen = ? WHERE token = ?", (now, caller.shim_token))
            if caller.participant_id:
                row = c.execute("SELECT * FROM participants WHERE id = ?", (caller.participant_id,)).fetchone()
                came_online = row is not None and not self._is_online(row, now)
                c.execute("UPDATE participants SET last_seen = ? WHERE id = ?", (now, caller.participant_id))
        if came_online:
            self._emit("participants", {})
        return {"participant_id": caller.participant_id}

    def session_heartbeat(self, harness: str, session_id: str) -> dict[str, Any]:
        """Keep a conversation online from its hook's side. `current` turns false once the
        session has ended (or was archived), which tells the caller to stop."""
        now = _now()
        with self.tx() as c:
            row = c.execute(
                "SELECT p.*, h.ended_at FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                " WHERE h.harness = ? AND h.session_id = ?",
                (harness, session_id),
            ).fetchone()
            if row is None or row["ended_at"] is not None or row["archived_at"] is not None:
                return {"current": False}
            came_online = not self._is_online(row, now)
            c.execute("UPDATE participants SET last_seen = ? WHERE id = ?", (now, row["id"]))
        if came_online:
            self._emit("participants", {})
        return {"current": True, "participant_id": row["id"]}

    def touch_human(self) -> None:
        """Keep Thomas online while a web UI tab is open."""
        self.heartbeat(Caller(participant_id=HUMAN_ID))

    @_changes_presence
    def shim_closed(self, caller: Caller) -> None:
        if not caller.shim_token:
            raise RelayError("not a shim token")
        with self.tx() as c:
            c.execute("DELETE FROM shims WHERE token = ?", (caller.shim_token,))
            others = c.execute(
                "SELECT 1 FROM shims WHERE participant_id = ? AND last_seen >= ?",
                (caller.participant_id, _now() - self.presence_timeout),
            ).fetchone()
            harness = c.execute("SELECT harness FROM participants WHERE id = ?", (caller.participant_id,)).fetchone()
            hook_presence = harness is not None and harness["harness"] in HOOK_PRESENCE_HARNESSES
            if caller.participant_id and others is None and not hook_presence:
                c.execute("UPDATE participants SET last_seen = NULL WHERE id = ?", (caller.participant_id,))

    def sweep(self) -> None:
        """Drop shims that stopped heartbeating, and stale pending bindings."""
        cutoff = _now() - self.presence_timeout
        with self.tx() as c:
            dropped = c.execute("DELETE FROM shims WHERE last_seen < ?", (cutoff,)).rowcount
            c.execute("DELETE FROM pending_bindings WHERE created_at < ? AND sticky = 0", (cutoff,))
            # A sticky binding lasts while its conversation has a live shim.
            c.execute(
                "DELETE FROM pending_bindings WHERE sticky = 1 AND created_at < ? AND participant_id NOT IN"
                " (SELECT participant_id FROM shims WHERE participant_id IS NOT NULL)",
                (cutoff,),
            )
        if dropped:
            self._emit("participants", {})

    # -- conversations ------------------------------------------------------

    def _channel(self, c: Any, name: str) -> int:
        row = c.execute(
            "SELECT id FROM conversations WHERE kind = 'channel' AND name = ?", (name.lstrip("#"),)
        ).fetchone()
        if row is None:
            raise NotFound(f"no channel #{name.lstrip('#')}")
        return row["id"]

    def _dm(self, c: Any, a: str, b: str, create: bool) -> int | None:
        key = "|".join(sorted((a, b)))
        row = c.execute("SELECT id FROM conversations WHERE dm_key = ?", (key,)).fetchone()
        if row is not None:
            return row["id"]
        if not create:
            return None
        cur = c.execute("INSERT INTO conversations (kind, dm_key, created_at) VALUES ('dm', ?, ?)", (key, _now()))
        cid = cur.lastrowid
        c.executemany(
            "INSERT OR IGNORE INTO conversation_members (conversation_id, participant_id) VALUES (?, ?)",
            [(cid, a), (cid, b)],
        )
        return cid

    def _message_dict(self, row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "sender_id": row["sender_id"],
            "body": row["body"],
            "requested_delivery": row["requested_delivery"],
            "granted_delivery": row["granted_delivery"],
            "downgrade_reason": row["downgrade_reason"],
            "created_at": row["created_at"],
        }

    def _grant(self, c: Any, recipient: str | None, requested: str, sender: str) -> tuple[str, str | None]:
        """The delivery mode a message gets, and why it got less than it asked for."""
        if requested == "normal" or recipient is None:
            return "normal", None
        row = c.execute("SELECT * FROM participants WHERE id = ?", (recipient,)).fetchone()
        if row["kind"] == "human":
            return "normal", None  # Thomas sees everything live in the web UI
        now = _now()
        if not self._is_online(row, now):
            return "normal", "the recipient is offline; it will see the message when it next checks Relay"
        listening = row["wake_outstanding"] or (
            row["wake_listener_at"] is not None and now - row["wake_listener_at"] <= self.presence_timeout
        )
        if not listening:
            if row["harness"] in NO_WAKE_HARNESSES:
                return "normal", (
                    f"immediate delivery reaches {row['harness']} agents only in a Switchboard terminal with"
                    f" follow-up delivery{INBOX_SUFFIX}"
                )
            return "normal", f"the recipient is not listening for immediate delivery right now{INBOX_SUFFIX}"
        if sender != HUMAN_ID:
            since = now - IMMEDIATE_WINDOW
            pair = c.execute(
                "SELECT COUNT(*) FROM wakes WHERE sender_id = ? AND participant_id = ? AND created_at > ?",
                (sender, recipient, since),
            ).fetchone()[0]
            minutes = int(IMMEDIATE_WINDOW // 60)
            if pair >= IMMEDIATE_PER_PAIR:
                return "normal", (
                    f"limit reached: at most {IMMEDIATE_PER_PAIR} immediate messages or mentions to the same"
                    f" participant in {minutes} minutes{INBOX_SUFFIX}"
                )
            total = c.execute(
                "SELECT COUNT(*) FROM wakes WHERE sender_id = ? AND created_at > ?", (sender, since)
            ).fetchone()[0]
            if total >= IMMEDIATE_PER_SENDER:
                return "normal", (
                    f"limit reached: at most {IMMEDIATE_PER_SENDER} immediate messages or mentions in"
                    f" {minutes} minutes{INBOX_SUFFIX}"
                )
        return "immediate", None

    def _add_wake(self, c: Any, recipient: str, message_id: int, sender: str, kind: str) -> None:
        c.execute(
            "INSERT INTO wakes (participant_id, message_id, sender_id, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            (recipient, message_id, sender, kind, _now()),
        )

    def _insert_message(
        self, c: Any, cid: int, sender: str, body: str, requested: str, recipient: str | None = None
    ) -> dict[str, Any]:
        requested = LEGACY_DELIVERY.get(requested, requested)
        if requested not in DELIVERY_MODES:
            raise RelayError(f"delivery must be one of {', '.join(DELIVERY_MODES)}")
        if sender != HUMAN_ID:
            recent = c.execute(
                "SELECT COUNT(*) FROM messages WHERE sender_id = ? AND created_at > ?", (sender, _now() - 60)
            ).fetchone()[0]
            if recent >= self.messages_per_minute:
                raise RateLimited(
                    f"rate limit: at most {self.messages_per_minute} messages a minute; try again shortly"
                )
        granted, reason = self._grant(c, recipient, requested, sender)
        cur = c.execute(
            "INSERT INTO messages (conversation_id, sender_id, body, requested_delivery, granted_delivery,"
            " downgrade_reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (cid, sender, body, requested, granted, reason, _now()),
        )
        row = c.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        # The sender has obviously read their own message.
        c.execute(
            "INSERT INTO read_state (participant_id, conversation_id, last_read_message_id) VALUES (?, ?, ?)"
            " ON CONFLICT DO UPDATE SET last_read_message_id = excluded.last_read_message_id",
            (sender, cid, row["id"]),
        )
        if granted == "immediate" and recipient is not None:
            self._add_wake(c, recipient, row["id"], sender, "dm")
        msg = self._message_dict(row)
        msg["mentions"] = []
        return msg

    def send_dm(self, caller: Caller, recipient_id: str, body: str, delivery: str = "normal") -> dict[str, Any]:
        sender = self._require_bound(caller)
        if not body.strip():
            raise RelayError("message is empty")
        if recipient_id == sender:
            raise RelayError("cannot DM yourself")
        self.get_participant(recipient_id)  # raises NotFound
        with self.tx() as c:
            cid = self._dm(c, sender, recipient_id, create=True)
            msg = self._insert_message(c, cid, sender, body, delivery, recipient=recipient_id)
        self._emit("message", msg)
        return {"message": msg, "recipient_id": recipient_id}

    def post_to_channel(self, caller: Caller, channel: str, body: str) -> dict[str, Any]:
        sender = self._require_bound(caller)
        if not body.strip():
            raise RelayError("message is empty")
        with self.tx() as c:
            cid = self._channel(c, channel)
            msg = self._insert_message(c, cid, sender, body, "normal")
            for pid in self._mention_targets(c, body, sender):
                granted, reason = self._grant(c, pid, "immediate", sender)
                c.execute(
                    "INSERT INTO mentions (message_id, participant_id, granted_delivery, downgrade_reason)"
                    " VALUES (?, ?, ?, ?)",
                    (msg["id"], pid, granted, reason),
                )
                if granted == "immediate":
                    self._add_wake(c, pid, msg["id"], sender, "mention")
            self._decorate(c, [msg])
        self._emit("message", msg)
        return {"message": msg, "channel": channel.lstrip("#")}

    def _mention_targets(self, c: Any, body: str, sender: str) -> list[str]:
        """Participants a post @mentions, by ID, nickname or Switchboard title.

        Case-insensitive; at each @ the longest name wins, so "@Switchboard Codex" is
        not read as "@Switchboard". A name several participants share mentions them all.
        """
        if "@" not in body:
            return []
        names: dict[str, set[str]] = {}
        usernames: dict[str, set[str]] = {}  # unique handles: one participant each
        for r in c.execute("SELECT * FROM participants WHERE archived_at IS NULL"):
            if r["username"]:
                usernames[r["username"].lower()] = {r["id"]}
            for n in (r["id"], r["nickname"], r["sb_title_user"], r["sb_title_external"], r["sb_title_harness"]):
                if n and len(n.strip()) >= 2:
                    names.setdefault(n.strip().lower(), set()).add(r["id"])
        low = body.lower()
        found: list[tuple[int, int, bool, set[str]]] = []
        for table, is_handle in ((usernames, True), (names, False)):
            for name, pids in table.items():
                needle = "@" + name
                i = low.find(needle)
                while i != -1:
                    end = i + len(needle)
                    starts_word = i == 0 or not _WORD.match(low[i - 1])
                    ends_word = end == len(low) or not _WORD.match(low[end])
                    if starts_word and ends_word:
                        found.append((i, end, is_handle, pids))
                    i = low.find(needle, i + 1)
        # By position; at one @ a username wins outright, then the longest label.
        found.sort(key=lambda f: (f[0], not f[2], f[0] - f[1]))
        out: list[str] = []
        taken_until = -1
        for start, end, _, pids in found:
            if start < taken_until:
                continue
            taken_until = end
            out.extend(sorted(p for p in pids if p != sender and p not in out))
        return out

    def _decorate(self, c: Any, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add each message's mentions and its sender's display name."""
        if not msgs:
            return msgs
        ids = [m["id"] for m in msgs]
        marks = ",".join("?" * len(ids))
        by_msg: dict[int, list[dict[str, Any]]] = {}
        for r in c.execute(
            f"SELECT mn.*, p.nickname, p.username, p.sb_title_user, p.sb_title_external, p.sb_title_harness, p.description,"
            f" p.model, p.kind, p.harness, p.id AS pid FROM mentions mn JOIN participants p ON p.id = mn.participant_id"
            f" WHERE mn.message_id IN ({marks}) ORDER BY mn.rowid",
            ids,
        ):
            by_msg.setdefault(r["message_id"], []).append({
                "participant_id": r["participant_id"],
                "display_name": self.display_name({**dict(r), "id": r["pid"]}),
                "granted_delivery": r["granted_delivery"],
                "downgrade_reason": r["downgrade_reason"],
            })
        senders = {m["sender_id"] for m in msgs}
        names = {
            r["id"]: self.display_name(r)
            for r in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(senders))})", list(senders))
        }
        for m in msgs:
            m["mentions"] = by_msg.get(m["id"], [])
            m["sender_name"] = names.get(m["sender_id"], m["sender_id"])
        return msgs

    def _unread_rows(self, c: Any, me: str) -> list[Any]:
        """Unread DMs and unread mentions of `me`, oldest first; `channel` is set for mentions."""
        dms = c.execute(
            """
            SELECT m.*, NULL AS channel FROM messages m
            JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.participant_id = ?
            LEFT JOIN read_state r ON r.conversation_id = m.conversation_id AND r.participant_id = ?
            WHERE m.sender_id != ? AND m.id > COALESCE(r.last_read_message_id, 0)
            """,
            (me, me, me),
        ).fetchall()
        mentions = c.execute(
            """
            SELECT m.*, conv.name AS channel FROM mentions mn
            JOIN messages m ON m.id = mn.message_id
            JOIN conversations conv ON conv.id = m.conversation_id
            WHERE mn.participant_id = ? AND mn.read_at IS NULL
            """,
            (me,),
        ).fetchall()
        return sorted([*dms, *mentions], key=lambda r: r["id"])

    def get_unread(self, caller: Caller) -> list[dict[str, Any]]:
        """Return the caller's unread DMs and mentions, oldest first, and mark them read."""
        me = self._require_bound(caller)
        with self.tx() as c:
            rows = self._unread_rows(c, me)
            last_by_conv: dict[int, int] = {}
            for r in rows:
                if r["channel"] is None:
                    last_by_conv[r["conversation_id"]] = r["id"]
            for cid, mid in last_by_conv.items():
                c.execute(
                    "INSERT INTO read_state (participant_id, conversation_id, last_read_message_id) VALUES (?, ?, ?)"
                    " ON CONFLICT DO UPDATE SET last_read_message_id ="
                    " MAX(last_read_message_id, excluded.last_read_message_id)",
                    (me, cid, mid),
                )
            self._mark_mentions_read(c, me, [r["id"] for r in rows if r["channel"] is not None])
            out = []
            for r in rows:
                m = self._message_dict(r)
                m["channel"] = f"#{r['channel']}" if r["channel"] else None
                out.append(m)
            self._decorate(c, out)
        return out

    def _mark_mentions_read(self, c: Any, me: str, message_ids: list[int]) -> None:
        if message_ids:
            c.execute(
                f"UPDATE mentions SET read_at = ? WHERE participant_id = ? AND read_at IS NULL"
                f" AND message_id IN ({','.join('?' * len(message_ids))})",
                (_now(), me, *message_ids),
            )

    def _who(self, p: Any) -> str:
        """How a notice names a participant: display name, plus host and ID for agents."""
        if p is None:
            return "someone"
        if p["kind"] == "human":
            return f"{self.display_name(p)}, your operator"
        return f"{self.display_name(p)} ({' · '.join(x for x in (p['host'], p['id']) if x)})"

    def inbox_notice(self, harness: str, session_id: str, turn: bool = False, start: bool = False) -> dict[str, Any]:
        """What a harness hook should tell the agent at a pause: new unread DMs, by sender.

        Each message is mentioned once. Only the count is shown; the agent reads the
        messages with get_unread_messages, which is what marks them read. Anything said
        starts with the recipient's identity line. `turn` (a prompt was submitted) is when
        an unnamed agent is asked to choose a username; `start` (session start, resume,
        clear, compaction) always gets the identity line, to refresh it.
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT p.* FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                " WHERE h.harness = ? AND h.session_id = ?",
                (harness, session_id),
            ).fetchone()
            if row is None or row["archived_at"] is not None:
                return {"context": None, "new": 0, "unread": 0}
            me = row["id"]
            header = self.identity_header(row)
            ask = turn and self._wants_name(row)
            if ask:
                c.execute("UPDATE participants SET name_prompts = name_prompts + 1 WHERE id = ?", (me,))
            extra = [self.naming_request(harness)] if ask else []
            rows = self._unread_rows(c, me)
            fresh = [r for r in rows if r["id"] > row["notified_message_id"]]  # not mentioned before
            if not fresh:
                said = "\n".join([header, *extra]) if (extra or start) else None
                return {"context": said, "new": 0, "unread": len(rows)}
            c.execute("UPDATE participants SET notified_message_id = ? WHERE id = ?", (fresh[-1]["id"], me))
            counts: dict[tuple[str, str | None], int] = {}
            for r in rows:
                key = (r["sender_id"], r["channel"])
                counts[key] = counts.get(key, 0) + 1
            ids = sorted({pid for pid, _ in counts})
            senders = {
                p["id"]: p for p in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(ids))})", ids)
            }

        parts = []
        for (pid, channel), n in counts.items():
            if channel is None:
                parts.append(f"{n} from {self._who(senders.get(pid))}")
            else:
                parts.append(f"{n} mention{'s' if n != 1 else ''} in #{channel} by {self._who(senders.get(pid))}")
        total = len(rows)
        context = (
            f"Relay: {total} unread message{'s' if total != 1 else ''} ({', '.join(parts)})."
            " Call get_unread_messages to read them."
        )
        return {"context": "\n".join([header, context, *extra]), "new": len(fresh), "unread": total}

    def wake_check(self, harness: str, session_id: str) -> dict[str, Any]:
        """One poll of a plugin's immediate-delivery listener.

        Records that the listener is there, and hands out the immediate DMs and
        mentions waiting for this conversation as one Relay prompt, each once. Ones
        already read some other way are dropped. `current` turns false once the
        session has ended, which tells the listener to stop.
        """
        now = _now()
        with self.tx() as c:
            row = c.execute(
                "SELECT p.*, h.ended_at FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                " WHERE h.harness = ? AND h.session_id = ?",
                (harness, session_id),
            ).fetchone()
            if row is None or row["ended_at"] is not None or row["archived_at"] is not None:
                return {"current": False, "wake": None}
            me = row["id"]
            c.execute("UPDATE participants SET wake_listener_at = ?, wake_outstanding = 0 WHERE id = ?", (now, me))
            unread = {r["id"] for r in self._unread_rows(c, me)}
            live = []
            for w in c.execute(
                "SELECT * FROM wakes WHERE participant_id = ? AND state = 'pending' ORDER BY id", (me,)
            ).fetchall():
                state = "sent" if w["message_id"] in unread else "dropped"
                c.execute("UPDATE wakes SET state = ?, sent_at = ? WHERE id = ?", (state, now, w["id"]))
                if state == "sent":
                    live.append(w)
            if not live:
                return {"current": True, "wake": None}
            c.execute("UPDATE participants SET wake_outstanding = 1 WHERE id = ?", (me,))
            ids = sorted({w["sender_id"] for w in live})
            senders = {
                p["id"]: p for p in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(ids))})", ids)
            }
            channels = {
                r["id"]: r["name"]
                for r in c.execute(
                    "SELECT m.id, conv.name FROM messages m JOIN conversations conv ON conv.id = m.conversation_id"
                    f" WHERE m.id IN ({','.join('?' * len(live))})",
                    [w["message_id"] for w in live],
                )
            }
        lines = [self.identity_header(row)]
        seen: set[tuple[str, str]] = set()
        for w in live:
            key = (w["sender_id"], w["kind"])
            if key in seen:
                continue
            seen.add(key)
            who = self._who(senders.get(w["sender_id"]))
            if w["kind"] == "dm":
                lines.append(
                    f"Relay: immediate message from {who}. Read it with Relay's get_unread_messages tool,"
                    f" then answer with send_dm to {w['sender_id']}."
                )
            else:
                channel = channels.get(w["message_id"]) or "general"
                lines.append(
                    f"Relay: {who} mentioned you in #{channel}. Read it with Relay's get_unread_messages tool,"
                    f" then answer in #{channel} with post_to_channel."
                )
        return {"current": True, "wake": "\n".join(lines), "count": len(live)}

    def history(self, caller: Caller, with_: str, limit: int = 50) -> list[dict[str, Any]]:
        """Messages in a DM with `with_` (a participant ID) or a channel (`#name`), newest last."""
        me = self._require_bound(caller)
        msgs = self.conversation_messages(me, with_, limit)
        if with_.startswith("#"):
            with self.tx() as c:
                self._mark_mentions_read(c, me, [m["id"] for m in msgs])
        return msgs

    def conversation_messages(self, viewer: str, with_: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.lock:
            c = self.db.conn
            if with_.startswith("#"):
                cid: int | None = self._channel(c, with_)
            else:
                self.get_participant(with_)
                cid = self._dm(c, viewer, with_, create=False)
            if cid is None:
                return []
            rows = c.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id",
                (cid, limit),
            ).fetchall()
            return self._decorate(c, [self._message_dict(r) for r in rows])

    # -- operator actions and views (web UI) ---------------------------------

    @_changes_presence
    def set_nickname(self, participant_id: str, nickname: str | None) -> dict[str, Any]:
        """Thomas's name for a participant. Empty or None clears it."""
        nickname = (nickname or "").strip() or None
        with self.tx() as c:
            if c.execute("UPDATE participants SET nickname = ? WHERE id = ?", (nickname, participant_id)).rowcount == 0:
                raise NotFound(f"no participant {participant_id!r}")
        return self.get_participant(participant_id)

    def switchboard_inventory(self, host: str, sessions: list[dict[str, Any]]) -> dict[str, Any]:
        """One host's Switchboard sessions: titles and Codex threads first, then Keep
        active, whose launches for that host come back in "restores"."""
        changed = self.apply_switchboard_sessions(host, sessions)
        return {"changed": changed, "restores": self.reconcile_restores(host, sessions)}

    def apply_switchboard_sessions(self, host: str, sessions: list[dict[str, Any]]) -> int:
        """Copy Switchboard session titles onto the participants they belong to.

        A Switchboard session reports the PID it launched. That is the harness PID a
        bound shim knows, or (when the harness sits behind wrappers, like Vibe under
        Switchboard's delivery adapter) one of the processes above the session-start
        hook; the nearest one wins. Only online participants are matched, since PIDs
        get reused. Titles are kept on the participant, so an agent keeps its name
        after it goes offline. Returns how many participants changed.
        """
        by_pid = {s["pid"]: s for s in sessions if s.get("pid") and s.get("status", "running") == "running"}
        # First follow conversation switches, so a resumed conversation gets its title in this pass.
        switched = self._follow_switchboard_conversations(host, by_pid.values())
        changed = 0
        now = _now()
        with self.tx() as c:
            matches: dict[str, tuple[int, Any, dict[str, Any]]] = {}  # participant -> (rank, row, sb)
            for r in c.execute(
                "SELECT s.harness_pid, p.* FROM shims s JOIN participants p ON p.id = s.participant_id"
                " WHERE s.host = ? AND s.harness_pid IS NOT NULL",
                (host,),
            ).fetchall():
                if (sb := by_pid.get(r["harness_pid"])) is not None:
                    matches[r["id"]] = (0, r, sb)
            for r in c.execute(
                "SELECT * FROM participants WHERE host = ? AND hook_ancestors IS NOT NULL AND kind = 'agent'", (host,)
            ).fetchall():
                if r["id"] in matches or not self._is_online(r, now):
                    continue
                chain = json.loads(r["hook_ancestors"])[:MAX_ANCESTOR_DEPTH]
                for rank, pid in enumerate(chain):
                    if (sb := by_pid.get(pid)) is not None:
                        matches[r["id"]] = (rank, r, sb)
                        break
            for _, r, sb in matches.values():
                titles = sb.get("titles") or {}
                new = (
                    sb.get("id"),
                    sb.get("agent"),
                    sb.get("cwd") or r["sb_cwd"],
                    titles.get("user") or sb.get("customTitle"),
                    titles.get("external"),
                    titles.get("harness") or sb.get("title"),
                )
                old = (r["sb_session_id"], r["sb_agent"], r["sb_cwd"], r["sb_title_user"], r["sb_title_external"],
                       r["sb_title_harness"])
                if new != old:
                    c.execute(
                        "UPDATE participants SET sb_session_id = ?, sb_agent = ?, sb_cwd = ?, sb_title_user = ?,"
                        " sb_title_external = ?, sb_title_harness = ? WHERE id = ?",
                        (*new, r["id"]),
                    )
                    changed += 1
        if changed:
            self._emit("participants", {})
        return changed + switched

    def _follow_switchboard_conversations(self, host: str, sessions: Any) -> int:
        """Treat a terminal switching conversation (seen by Switchboard) as a session start.

        The conversation it leaves goes offline; if no hook ever reported it (no model
        known), it was an empty startup thread and is archived unless it used Relay.
        """
        switched = 0
        for sb in sessions:
            conv = sb.get("conversation") or {}
            harness = SWITCHBOARD_CONVERSATIONS.get(conv.get("harness") or sb.get("agent") or "")
            conv_id, sb_id = conv.get("id"), sb.get("id")
            if not harness or not conv_id or not sb_id or self._sb_conversations.get(sb_id) == conv_id:
                continue
            previous = self._sb_conversations.get(sb_id)
            self._sb_conversations[sb_id] = conv_id
            if previous:
                row = self._one(
                    "SELECT p.model FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                    " WHERE h.harness = ? AND h.session_id = ?",
                    (harness, previous),
                )
                self.session_end(harness, previous, "switched", had_activity=None if row and row["model"] else False)
            # The adapter Switchboard launched is an ancestor of the harness's MCP servers.
            self.session_start(
                harness, host, conv_id, "switchboard", [sb["pid"]], cwd=sb.get("cwd") or "",
                profile=conv.get("profile") or "",
            )
            switched += 1
        return switched

    def list_conversations(self) -> list[dict[str, Any]]:
        """Every channel and DM, including DMs between agents, most recently active first."""
        with self.db.lock:
            c = self.db.conn
            rows = c.execute(
                """
                SELECT conv.*, MAX(m.id) AS last_message_id, MAX(m.created_at) AS last_message_at,
                       COUNT(m.id) AS message_count
                FROM conversations conv LEFT JOIN messages m ON m.conversation_id = conv.id
                GROUP BY conv.id
                ORDER BY conv.kind DESC, COALESCE(MAX(m.created_at), conv.created_at) DESC
                """
            ).fetchall()
            members: dict[int, list[str]] = {}
            for r in c.execute("SELECT conversation_id, participant_id FROM conversation_members"):
                members.setdefault(r["conversation_id"], []).append(r["participant_id"])
        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "name": r["name"],
                "members": sorted(members.get(r["id"], [])),
                "last_message_id": r["last_message_id"],
                "last_message_at": r["last_message_at"],
                "message_count": r["message_count"],
            }
            for r in rows
        ]

    def messages_in(self, conversation_id: int, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        with self.db.lock:
            rows = self.db.conn.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id",
                (conversation_id, limit),
            ).fetchall()
            return self._decorate(self.db.conn, [self._message_dict(r) for r in rows])
