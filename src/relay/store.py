"""Relay's domain logic: identities, binding, presence and messaging.

Everything here is synchronous and takes the database lock; the HTTP layer is a
thin wrapper around it.
"""

from __future__ import annotations

import json
import secrets
import time
import functools
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .db import Database

DELIVERY_MODES = ("normal", "immediate")
# Names from before the two-mode design; old shims still send "passive".
LEGACY_DELIVERY = {"passive": "normal", "active": "normal"}
HUMAN_ID = "thomas"
# Only the first few ancestors count: the harness is the shim's parent or
# grandparent (behind a `uv run`), and the hook's parent, grandparent or
# great-grandparent (behind a shell and `uv run`). Matching further up would
# join unrelated sessions through a shared terminal or tmux server.
MAX_ANCESTOR_DEPTH = 4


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
# what each terminal shows (Switchboard name -> Relay name). Codex fires its
# SessionStart hook only on a thread's first turn, so after a /resume the hook is
# silent until the next message; Switchboard sees the switch at once.
SWITCHBOARD_CONVERSATIONS = {"codex": "codex"}


def common_harness_pid(hook_ancestors: list[int], shim_ancestors: list[int]) -> int | None:
    """The nearest process both lists descend from, within MAX_ANCESTOR_DEPTH of each."""
    shim_near = shim_ancestors[:MAX_ANCESTOR_DEPTH]
    for pid in hook_ancestors[:MAX_ANCESTOR_DEPTH]:
        if pid in shim_near:
            return pid
    return None


class Store:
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
        """Thomas's nickname, else a Switchboard title (his, then the API's, then the
        harness's), else description, model and ID so same-folder agents stay distinct.
        Host and ID are shown next to every name by the UI, so titles stay bare."""
        if row["nickname"]:
            return row["nickname"]
        for title in (row["sb_title_user"], row["sb_title_external"], row["sb_title_harness"]):
            if title:
                return title
        model = f" ({row['model']})" if row["model"] else ""
        if row["kind"] != "agent":
            return row["description"] or row["id"]
        return f"{row['description'] or row['harness'] or 'agent'}{model} {row['id']}"

    def _describe(self, row: Any, now: float) -> dict[str, Any]:
        name = self.display_name(row)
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
            "switchboard_session_id": row["sb_session_id"],
            "host": row["host"],
            "kind": row["kind"],
            "lifetime": row["lifetime"],
            "status": status,
        }

    def get_participant(self, participant_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM participants WHERE id = ?", (participant_id,))
        if row is None:
            raise NotFound(f"no participant {participant_id!r}")
        return self._describe(row, _now())

    def list_participants(self, online_only: bool = False) -> list[dict[str, Any]]:
        now = _now()
        rows = self._all("SELECT * FROM participants ORDER BY created_at")
        out = [self._describe(r, now) for r in rows]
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
                "UPDATE participants SET harness_profile = ?, delivery_modes = ? WHERE id = ?", (profile, modes, pid)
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
            c.execute("UPDATE participants SET last_seen = NULL WHERE id = ?", (pid,))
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

    def _grant(self, c: Any, recipient: str | None, requested: str) -> tuple[str, str | None]:
        """The delivery mode a message gets, and why it got less than it asked for."""
        if requested == "normal" or recipient is None:
            return "normal", None
        row = c.execute("SELECT * FROM participants WHERE id = ?", (recipient,)).fetchone()
        if not self._is_online(row, _now()):
            return "normal", "the recipient is offline; it will see the message when it next checks Relay"
        if "immediate" in set((row["delivery_modes"] or "").split(",")):
            return "immediate", None
        return "normal", "immediate delivery is not available for the recipient's harness yet"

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
        granted, reason = self._grant(c, recipient, requested)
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
        return self._message_dict(row)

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
        self._emit("message", msg)
        return {"message": msg, "channel": channel.lstrip("#")}

    def get_unread(self, caller: Caller) -> list[dict[str, Any]]:
        """Return the caller's unread DMs, oldest first, and mark them read."""
        me = self._require_bound(caller)
        with self.tx() as c:
            rows = c.execute(
                """
                SELECT m.* FROM messages m
                JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.participant_id = ?
                LEFT JOIN read_state r ON r.conversation_id = m.conversation_id AND r.participant_id = ?
                WHERE m.sender_id != ? AND m.id > COALESCE(r.last_read_message_id, 0)
                ORDER BY m.id
                """,
                (me, me, me),
            ).fetchall()
            last_by_conv: dict[int, int] = {}
            for r in rows:
                last_by_conv[r["conversation_id"]] = r["id"]
            for cid, mid in last_by_conv.items():
                c.execute(
                    "INSERT INTO read_state (participant_id, conversation_id, last_read_message_id) VALUES (?, ?, ?)"
                    " ON CONFLICT DO UPDATE SET last_read_message_id ="
                    " MAX(last_read_message_id, excluded.last_read_message_id)",
                    (me, cid, mid),
                )
        return [self._message_dict(r) for r in rows]

    def inbox_notice(self, harness: str, session_id: str) -> dict[str, Any]:
        """What a harness hook should tell the agent at a pause: new unread DMs, by sender.

        Each message is mentioned once. Only the count is shown; the agent reads the
        messages with get_unread_messages, which is what marks them read.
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
            rows = c.execute(
                """
                SELECT m.id, m.sender_id FROM messages m
                JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.participant_id = ?
                LEFT JOIN read_state r ON r.conversation_id = m.conversation_id AND r.participant_id = ?
                WHERE m.sender_id != ? AND m.id > COALESCE(r.last_read_message_id, 0)
                ORDER BY m.id
                """,
                (me, me, me),
            ).fetchall()
            fresh = [r for r in rows if r["id"] > row["notified_message_id"]]  # not mentioned before
            if not fresh:
                return {"context": None, "new": 0, "unread": len(rows)}
            c.execute("UPDATE participants SET notified_message_id = ? WHERE id = ?", (fresh[-1]["id"], me))
            counts: dict[str, int] = {}
            for r in rows:
                counts[r["sender_id"]] = counts.get(r["sender_id"], 0) + 1
            senders = {
                p["id"]: p
                for p in c.execute(
                    f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(counts))})", list(counts)
                )
            }

        def who(pid: str) -> str:
            p = senders.get(pid)
            if p is None:
                return pid
            if p["kind"] == "human":
                return f"{self.display_name(p)}, your operator"
            return f"{self.display_name(p)} ({' · '.join(x for x in (p['host'], p['id']) if x)})"

        total = len(rows)
        parts = ", ".join(f"{n} from {who(pid)}" for pid, n in counts.items())
        context = (
            f"Relay: {total} unread message{'s' if total != 1 else ''} ({parts})."
            " Call get_unread_messages when convenient to read them; replying is optional."
        )
        return {"context": context, "new": len(fresh), "unread": total}

    def history(self, caller: Caller, with_: str, limit: int = 50) -> list[dict[str, Any]]:
        """Messages in a DM with `with_` (a participant ID) or a channel (`#name`), newest last."""
        me = self._require_bound(caller)
        return self.conversation_messages(me, with_, limit)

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
        return [self._message_dict(r) for r in rows]

    # -- operator actions and views (web UI) ---------------------------------

    @_changes_presence
    def set_nickname(self, participant_id: str, nickname: str | None) -> dict[str, Any]:
        """Thomas's name for a participant. Empty or None clears it."""
        nickname = (nickname or "").strip() or None
        with self.tx() as c:
            if c.execute("UPDATE participants SET nickname = ? WHERE id = ?", (nickname, participant_id)).rowcount == 0:
                raise NotFound(f"no participant {participant_id!r}")
        return self.get_participant(participant_id)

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
                    titles.get("user") or sb.get("customTitle"),
                    titles.get("external"),
                    titles.get("harness") or sb.get("title"),
                )
                old = (r["sb_session_id"], r["sb_agent"], r["sb_title_user"], r["sb_title_external"], r["sb_title_harness"])
                if new != old:
                    c.execute(
                        "UPDATE participants SET sb_session_id = ?, sb_agent = ?, sb_title_user = ?,"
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
        return [self._message_dict(r) for r in rows]
