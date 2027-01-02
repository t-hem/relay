"""Relay's domain logic: identities, binding, presence and messaging.

Everything here is synchronous and takes the database lock; the HTTP layer is a
thin wrapper around it.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import functools
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from .config import HUMAN_ID, OPERATOR, OPERATOR_NAME
from . import agentjson, agentview, config
from .acks import AcksMixin
from .attention import AttentionMixin
from .files import FilesMixin
from .activity import ActivityMixin
from .external import ExternalMixin, hashed
from .db import Database
from .channels import ChannelsMixin
from .mentions import MentionsMixin, live_text
from .permissions import PermissionsMixin
from .tasks import TasksMixin
from .contacts import ContactsMixin
from .context import ContextMixin
from .teams import TeamsMixin
from .wakes import WakesMixin
from .identity import IdentityMixin, agent_name, one_line

DELIVERY_MODES = ("normal", "immediate")
# Names from before the two-mode design; old shims still send "passive".
LEGACY_DELIVERY = {"passive": "normal", "active": "normal"}
# Only the first few ancestors count: the harness is the shim's parent or
# grandparent (behind a `uv run`), and the hook's parent, grandparent or
# great-grandparent (behind a shell and `uv run`). Matching further up would
# join unrelated sessions through a shared terminal or tmux server.
MAX_ANCESTOR_DEPTH = 4

# Why a channel post reached someone (mentions.reason). Configured reasons are the operator's
# settings, so the sender's overall wake limit doesn't apply to them.
MENTION_REASONS = ("mention", "reply", "group", "role", "here")
TRANSPORT_STATES = ("queued", "delivered", "failed", "uncertain")
CONFIGURED_REASONS = ("always_receive", "always_send")
# The Bridge calls a wake "uncertain" from the moment it hands it to the harness until the agent
# picks it up. For this long that is shown as "waiting": an ordinary wait, not a problem.
WAKE_CONFIRM_WAIT = 60.0
# A turn Relay heard start but never heard end (a crash, an old hook) stops holding wakes after this.
TURN_HOLD = 900.0
# New channel posts shown in one transcript; older new ones are left to get_conversation_history.
NEW_CAP = 40
# The web page: messages shown before one it goes back to, the most it holds, and how much of a replied-to message it shows.
PAGE_BEFORE, PAGE_MAX, PARENT_EXCERPT = 40, 5000, 200
INBOX_SUFFIX = ". The message waits in their inbox and they are told at their next action"
_WORD = re.compile(r"[\w-]")


class RelayError(Exception):
    status = 400


class NotFound(RelayError):
    status = 404


class Unauthorized(RelayError):
    status = 401


class RateLimited(RelayError):
    status = 429


class Conflict(RelayError):
    """An edit based on an old revision. `current` is the record as it is now."""

    status = 409

    def __init__(self, message: str, current: dict[str, Any] | None = None):
        super().__init__(message)
        self.current = current


class Forbidden(RelayError):
    status = 403

    def __init__(self, message: str, permission: str | None = None):
        super().__init__(message)
        self.permission = permission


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
# Investigation: Switchboard commit d5dfefbf
SWITCHBOARD_CONVERSATIONS = {"codex": "codex"}
# What Switchboard calls each harness -> what Relay does, to find whose conversation a terminal shows.
SWITCHBOARD_HARNESSES = {"claude": "claude-code", "codex": "codex", "vibe": "vibe", "pi": "pi"}


log = logging.getLogger("relay.identity")
UNIDENTIFIED_WARN = 60.0   # a tool process nobody has claimed by then is worth a log line
UNIDENTIFIED_AGAIN = 600.0  # between two warnings about the same one


def common_harness_pid(hook_ancestors: list[int], shim_ancestors: list[int]) -> int | None:
    """The nearest process both lists descend from, within MAX_ANCESTOR_DEPTH of each."""
    shim_near = shim_ancestors[:MAX_ANCESTOR_DEPTH]
    for pid in hook_ancestors[:MAX_ANCESTOR_DEPTH]:
        if pid in shim_near:
            return pid
    return None


# How far up the hook's chain the process it shares with a shim may sit, outside Vibe: the
# harness itself, first (Claude Code's CLAUDE_PID) or behind the shell that ran the hook.
# Anything higher is a process above several harnesses (a terminal server, Switchboard's
# daemon), which a sibling conversation's shim, maybe one still closing, shares too.
HARNESS_RANK = 1


def harness_match(harness: str, hook_ancestors: list[int], shim_ancestors: list[int]) -> int | None:
    """The harness process a hook and a shim share, or None if they belong to different ones."""
    pid = common_harness_pid(hook_ancestors, shim_ancestors)
    if pid is None:
        return None
    if harness not in MULTI_SHIM_HARNESSES and hook_ancestors.index(pid) > HARNESS_RANK:
        return None
    return pid


class Store(AcksMixin, AttentionMixin, ContactsMixin, FilesMixin, ExternalMixin, IdentityMixin, ChannelsMixin, PermissionsMixin, MentionsMixin, TasksMixin, ContextMixin, TeamsMixin, WakesMixin, ActivityMixin):
    def __init__(self, db: Database, presence_timeout: float = 45.0, messages_per_minute: int = 20):
        self.db = db
        self.presence_timeout = presence_timeout
        self.messages_per_minute = messages_per_minute
        self._unidentified: dict[str, tuple[float, str]] = {}  # tool process -> last warning about it
        self.text_format = config.text_format()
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

    def timezone(self) -> ZoneInfo:
        """The zone every time is shown in: the one set in Relay's settings, else this machine's."""
        row = self._one("SELECT value FROM settings WHERE key = 'timezone'")
        return ZoneInfo(json.loads(row["value"]) if row is not None else config.local_timezone())

    def set_timezone(self, name: Any) -> str:
        """An IANA name such as America/Chicago. Stored times are unaffected."""
        name = str(name or "").strip()
        try:
            ZoneInfo(name)
        except (KeyError, ValueError, OSError):  # unknown, malformed or a directory
            raise RelayError(f"{name or 'an empty name'} isn't a time zone name; use one like America/Chicago") from None
        with self.tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES ('timezone', ?) ON CONFLICT DO UPDATE SET value = excluded.value",
                      (json.dumps(name),))
        self._emit("participants", {})
        return name

    def _ensure_defaults(self) -> None:
        with self.tx() as c:
            other = c.execute("SELECT id FROM participants WHERE kind = 'human' AND id != ?", (HUMAN_ID,)).fetchone()
            if other is not None:
                raise RuntimeError(f"this database's operator is {other['id']!r}, but RELAY_OPERATOR or {config.operator_file()} says {HUMAN_ID!r}."
                                   f" Put the name that goes with {other['id']!r} there")
            c.execute(
                "INSERT INTO participants (id, kind, lifetime, description, created_at) VALUES (?, 'human', 'permanent', ?, ?)"
                " ON CONFLICT DO UPDATE SET description = excluded.description",
                (HUMAN_ID, OPERATOR_NAME, _now()),
            )
            # Check first: INSERT OR IGNORE would still use up an AUTOINCREMENT ID on every start.
            if c.execute("SELECT 1 FROM conversations WHERE name = 'general'").fetchone() is None:
                c.execute(
                    "INSERT INTO conversations (kind, name, created_at) VALUES ('channel', 'general', ?)", (_now(),)
                )
            self._move_general_settings(c)
            self._seed_roles(c)
            self._clear_default_activities(c)

    # -- participants -------------------------------------------------------

    def _is_online(self, row: Any, now: float) -> bool:
        if row["archived_at"] is not None or row["last_seen"] is None:
            return False
        return now - row["last_seen"] <= self.presence_timeout

    @staticmethod
    def display_name(row: Any) -> str:
        """What the web UI calls a participant: "<username> • <application>". An agent missing either
        shows "Temp" or "Unassigned" in its place; nothing is stored for it."""
        if row["kind"] != "agent":
            return row["username"] or row["description"] or row["id"]
        return f"{row['username'] or 'Temp'} • {row['application'] or 'Unassigned'}"

    def _describe(self, row: Any, now: float) -> dict[str, Any]:
        if row["archived_at"] is not None:
            status = "archived"
        else:
            status = "online" if self._is_online(row, now) else "offline"
        return {
            "id": row["id"],
            "display_name": self.display_name(row),
            "description": row["description"],
            "model": row["model"],
            "harness": row["harness"],
            "harness_profile": row["sb_agent"] or row["harness_profile"],
            "username": row["username"],
            "application": row["application"] or None,
            "responsibilities": row["responsibilities"] or None,
            "responsibilities_source": row["responsibilities_source"] if row["responsibilities"] else None,
            "switchboard_session_id": row["sb_session_id"],
            "host": row["host"],
            "directory": row["directory"] or None,
            "kind": row["kind"],
            "lifetime": row["lifetime"],
            "status": status,
            "wake_problem": self._wake_problem(row, now) if row["kind"] == "agent" else "not an agent",
        }

    def get_participant(self, participant_id: str) -> dict[str, Any]:
        participant_id = self._named(participant_id)
        row = self._one("SELECT * FROM participants WHERE id = ?", (participant_id,))
        if row is None:
            raise NotFound(f"no participant {participant_id!r}")
        return {**self._describe(row, _now()), "contact_for": self._contacts_by_agent().get(participant_id, [])}

    def _named(self, ref: str) -> str:
        """The ID behind @username or @ID; anything without an @ is taken to be an ID already. A name
        someone used before still leads to them: nobody else can take it."""
        if not ref.startswith("@"):
            return ref
        name = ref[1:].strip()
        row = self._one("SELECT id FROM participants WHERE id = ? UNION ALL SELECT participant_id FROM handles"
                        " WHERE handle_lower = ? AND kind = 'username'", (name.lower(), name.lower()))
        if row is None:
            raise NotFound(f"nobody is called {ref!r}")
        return row[0]

    def list_participants(self, online_only: bool = False) -> list[dict[str, Any]]:
        now = _now()
        rows = self._all("SELECT * FROM participants ORDER BY created_at")
        contacts = self._contacts_by_agent()
        out = [{**self._describe(r, now), "contact_for": contacts.get(r["id"], [])} for r in rows]
        if online_only:
            out = [p for p in out if p["status"] == "online"]
        return out

    @_changes_presence
    def update_profile(self, caller: Caller, description: str | None = None, model: str | None = None) -> dict[str, Any]:
        pid = self._require_bound(caller)
        with self.tx() as c:
            if description is not None:
                self._set_activity(c, pid, description)
            if model is not None:
                c.execute("UPDATE participants SET model = ? WHERE id = ?", (model.strip(), pid))
        return self.get_participant(pid)

    # -- authentication -----------------------------------------------------

    def authenticate(self, token: str | None) -> Caller:
        if not token:
            raise Unauthorized("missing bearer token")
        row = self._one("SELECT participant_id FROM shims WHERE token = ?", (token,))
        if row is not None:
            return Caller(participant_id=row["participant_id"] or self._link_by_process(token), shim_token=token)
        row = self._one("SELECT id FROM participants WHERE app_token = ?", (hashed(token),))
        if row is not None:
            return Caller(participant_id=row["id"])
        raise Unauthorized("unknown token")

    def _require_bound(self, caller: Caller) -> str:
        if caller.participant_id is None:
            shim = self._one("SELECT * FROM shims WHERE token = ?", (caller.shim_token,)) if caller.shim_token else None
            which = f" for {self._process_of(shim)}" if shim is not None else ""
            if shim is not None:
                self._warn_unidentified(shim, "refused a tool call from")
            raise RelayError(
                "this conversation isn't identified yet, so nothing was done. Relay doesn't know which agent is calling;"
                " your request itself wasn't checked and needs no change. Try the call once more in 15 seconds."
                f" If it still fails, continue without Relay and tell {OPERATOR} that Relay has no identity{which}."
                " Its log on the server (relay.identity) says why"
            )
        return caller.participant_id

    @staticmethod
    def _process_of(shim: Any) -> str:
        pids = json.loads(shim["ancestors"])
        return f"{shim['harness']} process {pids[0] if pids else 'unknown'} on {shim['host']}"

    def _warn_unidentified(self, shim: Any, what: str) -> None:
        now = _now()
        for token in [t for t, (at, _) in self._unidentified.items() if now - at > 2 * UNIDENTIFIED_AGAIN]:
            del self._unidentified[token]
        at, said = self._unidentified.get(shim["token"], (0.0, ""))
        if said == what and now - at < UNIDENTIFIED_AGAIN:
            return
        self._unidentified[shim["token"]] = (now, what)
        if what == "still waiting for" and not shim["bridge_problem"]:
            # Claude Code reports its conversation only at the first prompt, which can be hours away.
            # If something is wrong instead, the first tool call is refused, and that is a warning.
            log.info("%s %s, which has no identity yet: normal for a session that hasn't had its first prompt", what,
                     self._process_of(shim))
            return
        log.warning("%s %s, which has no identity %d s after it started: no session reported that process, and %s", what,
                    self._process_of(shim), now - shim["created_at"],
                    f"Harness Bridge said \"{shim['bridge_problem']}\"" if shim["bridge_problem"] else "Harness Bridge gave no reason")

    def _link_by_process(self, token: str) -> str | None:
        """Link a tool process that nothing has identified yet, if its session is known by now."""
        with self.tx() as c:
            shim = c.execute("SELECT * FROM shims WHERE token = ?", (token,)).fetchone()
            if shim is None or shim["participant_id"]:
                return shim["participant_id"] if shim is not None else None
            now = _now()
            pid = self._session_of(c, shim["harness"], shim["host"], json.loads(shim["ancestors"]), now)
            if pid is not None:
                self._attach(c, token, pid, now, None)
        if pid is not None:
            self._log_linked(shim, pid)
        return pid

    def _log_linked(self, shim: Any, pid: str) -> None:
        self._unidentified.pop(shim["token"], None)
        log.info("linked %s to %s by its process%s", self._process_of(shim), pid,
                 f"; Harness Bridge said \"{shim['bridge_problem']}\"" if shim["bridge_problem"] else "")

    # -- harness binding ----------------------------------------------------

    @_changes_presence
    def register_shim(
        self, harness: str, host: str, ancestors: list[int], resume_participant_id: str | None = None,
        bridge_conversation: str | None = None, bridge_harness_pid: int | None = None, bridge_problem: str = "",
    ) -> dict[str, Any]:
        """Register a shim. `resume_participant_id` lets a shim whose registration was
        swept (laptop asleep, service restarted) reclaim the conversation it was bound to."""
        token = secrets.token_urlsafe(24)
        now = _now()
        with self.tx() as c:
            c.execute(
                "INSERT INTO shims (token, harness, host, ancestors, last_seen, created_at, bridge_problem) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (token, harness, host, json.dumps(ancestors), now, now, bridge_problem[:200]),
            )
            if resume_participant_id:
                row = c.execute(
                    "SELECT id FROM participants WHERE id = ? AND kind = 'agent' AND harness = ?",
                    (resume_participant_id, harness),
                ).fetchone()
                if row is not None:
                    self._attach(c, token, row["id"], now, None)
                    return {"token": token, "participant_id": row["id"]}
            if bridge_conversation:
                # The session's Bridge binding vouched for the conversation (peer credentials).
                row = c.execute(
                    "SELECT hs.participant_id FROM harness_sessions hs JOIN participants p ON p.id = hs.participant_id"
                    " WHERE hs.session_id = ? AND p.harness = ? AND p.host = ? ORDER BY hs.created_at DESC LIMIT 1",
                    (bridge_conversation, harness, host),
                ).fetchone()
                if row is not None:
                    self._attach(c, token, row["participant_id"], now, [bridge_harness_pid] if bridge_harness_pid else None)
                    return {"token": token, "participant_id": row["participant_id"]}
            if (pid := self._session_of(c, harness, host, ancestors, now)) is not None:
                self._attach(c, token, pid, now, None)
                self._log_linked(c.execute("SELECT * FROM shims WHERE token = ?", (token,)).fetchone(), pid)
                return {"token": token, "participant_id": pid}
            # A hook may have reported before this shim started.
            pending = c.execute(
                "SELECT * FROM pending_bindings WHERE harness = ? AND host = ? ORDER BY id DESC",
                (harness, host),
            ).fetchall()
            for p in pending:
                if harness_match(harness, json.loads(p["ancestors"]), ancestors) is None:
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

    def _session_of(self, c: Any, harness: str, host: str, ancestors: list[int], now: float) -> str | None:
        """The agent whose harness process started this shim, by the PID its session reported. A harness can
        restart its MCP servers in mid-session, and nothing reports the session again then. Only online agents
        count, since PIDs get reused, and two with the same process are not guessed between."""
        if not ancestors or harness in MULTI_SHIM_HARNESSES:
            return None
        found = [
            r["id"] for r in c.execute(
                "SELECT * FROM participants WHERE kind = 'agent' AND harness = ? AND host = ? AND hook_ancestors IS NOT NULL"
                " AND archived_at IS NULL AND EXISTS (SELECT 1 FROM harness_sessions h WHERE h.participant_id = participants.id"
                " AND h.ended_at IS NULL)", (harness, host),
            ).fetchall()
            if self._is_online(r, now) and json.loads(r["hook_ancestors"])[:1] == ancestors[:1]
        ]
        return found[0] if len(found) == 1 else None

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
        wake_problem: str | None = None,
        turn: str | None = None,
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
                c.execute(
                    "INSERT INTO participants (id, kind, lifetime, model, harness, host, created_at, active_at, activity_remind_at)"
                    " VALUES (?, 'agent', 'temporary', ?, ?, ?, ?, ?, 0)",
                    (pid, model, harness, host, now, now),
                )
                c.execute(
                    "INSERT INTO harness_sessions (harness, session_id, participant_id, parent_session_id, cwd, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (harness, session_id, pid, parent_session_id, cwd, now),
                )
                c.execute("UPDATE participants SET directory = ? WHERE id = ?", (cwd, pid))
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
                "UPDATE participants SET harness_profile = ?, delivery_modes = ?, tools_revision = ?,"
                " turn_busy_at = ?, turn_events = ? WHERE id = ?",
                # Without `turn`, whether turns are reported shows only once one ends. relay-bridge says it at
                # once, also when it reconnects in the middle of a turn, so that wakes are held from the start.
                (profile, modes, tools_revision, now if turn == "busy" else None, int(turn is not None), pid),
            )
            if wake_problem is not None:  # only relay-bridge knows; a hook's report leaves it alone
                c.execute("UPDATE participants SET wake_problem = ? WHERE id = ?", (wake_problem[:60], pid))

            if harness in MULTI_SHIM_HARNESSES:
                near = ancestors[:MAX_ANCESTOR_DEPTH]
                tokens = [
                    t for t in self._find_shims(c, harness, host, ancestors)
                    if (a := self._shim_ancestors(c, t)) and a[0] in near  # a child of this process
                ]
                for token in tokens:
                    self._attach(c, token, pid, now, ancestors)
                # This process now runs this conversation: forget what it ran before.
                chain = ancestors
                for old in c.execute(
                    "SELECT id, ancestors, participant_id FROM pending_bindings WHERE harness = ? AND host = ? AND sticky = 1",
                    (harness, host),
                ).fetchall():
                    # relay-bridge knows only the launcher; the hook's chain also names the
                    # process that starts the shims. Keep the fuller one, whichever came first.
                    if old["participant_id"] == pid and set(ancestors) < set(json.loads(old["ancestors"])):
                        chain = json.loads(old["ancestors"])
                    if common_harness_pid(json.loads(old["ancestors"]), ancestors) is not None:
                        c.execute("DELETE FROM pending_bindings WHERE id = ?", (old["id"],))
                c.execute(
                    "INSERT INTO pending_bindings (harness, host, ancestors, participant_id, created_at, sticky)"
                    " VALUES (?, ?, ?, ?, ?, 1)",
                    (harness, host, json.dumps(chain), pid, now),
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
            pid = harness_match(harness, ancestors, json.loads(r["ancestors"]))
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
        asked = c.execute("SELECT 1 FROM attention_requests WHERE participant_id = ? LIMIT 1", (pid,)).fetchone()
        return sent is not None or member is not None or asked is not None

    def heartbeat(self, caller: Caller) -> dict[str, Any]:
        now = _now()
        came_online = False
        with self.tx() as c:
            if caller.shim_token:
                c.execute("UPDATE shims SET last_seen = ? WHERE token = ?", (now, caller.shim_token))
                if caller.participant_id is None:
                    shim = c.execute("SELECT * FROM shims WHERE token = ?", (caller.shim_token,)).fetchone()
                    if shim is not None and now - shim["created_at"] >= UNIDENTIFIED_WARN:
                        self._warn_unidentified(shim, "still waiting for")
            if caller.participant_id:
                row = c.execute("SELECT * FROM participants WHERE id = ?", (caller.participant_id,)).fetchone()
                came_online = row is not None and not self._is_online(row, now)
                c.execute("UPDATE participants SET last_seen = ? WHERE id = ?", (now, caller.participant_id))
        if came_online:
            self._emit("participants", {})
        return {"participant_id": caller.participant_id}

    def session_heartbeat(self, harness: str, session_id: str, cwd: str | None = None) -> dict[str, Any]:
        """Keep a conversation online from its hook's side. `current` turns false once the
        session has ended (or was archived), which tells the caller to stop. `cwd` is the
        folder the harness is in now, if the caller can tell."""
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
            moved = bool(cwd) and cwd != row["directory"]
            c.execute("UPDATE participants SET last_seen = ?, directory = ? WHERE id = ?", (now, cwd if moved else row["directory"], row["id"]))
        if came_online or moved:
            self._emit("participants", {})
        return {"current": True, "participant_id": row["id"]}

    def touch_human(self) -> None:
        """Keep the operator online while a web UI tab is open."""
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
            # A sticky binding lasts while its conversation has a live shim or is open (Vibe starts
            # its MCP servers only when first needed, which can be long after the session starts).
            c.execute(
                "DELETE FROM pending_bindings WHERE sticky = 1 AND created_at < ? AND participant_id NOT IN"
                " (SELECT participant_id FROM shims WHERE participant_id IS NOT NULL)"
                " AND participant_id NOT IN (SELECT id FROM participants WHERE last_seen >= ?)",
                (cutoff, cutoff),
            )
            dropped += self._expire_activities(c, _now())
        if self.expire_files():
            self._emit("ack", {})  # the page shows them as unavailable
        if dropped:
            self._emit("participants", {})

    # -- conversations ------------------------------------------------------

    def _channel(self, c: Any, name: str) -> int:
        return self._channel_row(c, name)["id"]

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
            "reply_to": row["reply_to"],
            "created_at": row["created_at"],
        }

    def _grant(
        self, c: Any, recipient: str | None, requested: str, sender: str, configured: bool = False, dm: bool = False
    ) -> tuple[str, str | None]:
        """The delivery mode a message gets, and why it got less than it asked for.

        `configured`: the operator's settings asked for this immediate delivery (an always-send
        sender or an always-receive recipient), so the sender's overall limit does not
        apply; the per-recipient limit still does, so two agents cannot wake each other
        without end."""
        if requested == "normal" or recipient is None:
            return "normal", None
        row = c.execute("SELECT * FROM participants WHERE id = ?", (recipient,)).fetchone()
        if row["kind"] == "human":
            return "normal", None  # the operator sees everything live in the web UI
        now = _now()
        problem = self._wake_problem(row, now)
        if problem == "offline":
            return "normal", "they are offline and will see the message when they next check Relay"
        if problem == "adapter unverified":
            return "normal", f"their harness adapter hasn't been verified for waking{INBOX_SUFFIX}"
        if problem:
            return "normal", f"nothing is listening for wakes in their session{INBOX_SUFFIX}"
        if sender != HUMAN_ID:
            limit = self._wake_limit_reached(c, sender, recipient, now, configured)
            if limit:
                return "normal", limit + INBOX_SUFFIX
        return "immediate", None

    def _add_wake(self, c: Any, recipient: str, message_id: int | None, sender: str, kind: str) -> None:
        c.execute(
            "INSERT INTO wakes (participant_id, message_id, sender_id, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            (recipient, message_id, sender, kind, _now()),
        )

    def _insert_message(
        self, c: Any, cid: int, sender: str, body: str, requested: str, recipient: str | None = None,
        reply_to: int | None = None, files: list[str] | None = None,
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
        granted, reason = self._grant(c, recipient, requested, sender, dm=True)
        cur = c.execute(
            "INSERT INTO messages (conversation_id, sender_id, body, requested_delivery, granted_delivery,"
            " downgrade_reason, reply_to, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (cid, sender, body, requested, granted, reason, self._check_reply_to(c, sender, cid, reply_to), _now()),
        )
        row = c.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        if files:
            self._attach_files(c, sender, row["id"], files)
        # The sender has read their own message, but not a DM that came while they were writing it.
        if recipient is None or sender == HUMAN_ID or not self._first_unread_dm(c, sender, cid):
            self._advance_cursor(c, sender, cid, row["id"])
        if granted == "immediate" and recipient is not None:
            self._add_wake(c, recipient, row["id"], sender, "dm")
        msg = self._message_dict(row)
        msg["mentions"] = []
        return msg

    def send_dm(self, caller: Caller, recipient_id: str, body: str, reply_to: int | None = None, files: list[str] | None = None) -> dict[str, Any]:
        """Every DM asks to wake its recipient; it lands in the inbox instead when the recipient
        can't be woken right now (offline, not listening, or the per-pair limit), and says why."""
        sender = self._require_bound(caller)
        if not body.strip():
            raise RelayError("message is empty")
        recipient_id = self._named(recipient_id)
        if recipient_id == sender:
            raise RelayError("cannot DM yourself")
        self.get_participant(recipient_id)  # raises NotFound
        with self.tx() as c:
            self._require(c, sender, "dm.send", what="sending a direct message")
            cid = self._dm(c, sender, recipient_id, create=True)
            msg = self._insert_message(c, cid, sender, body, "immediate", recipient=recipient_id, reply_to=reply_to, files=files)
        self._emit("message", msg)
        return {"message": msg, "recipient_id": recipient_id}

    def post_to_channel(self, caller: Caller, channel: str, body: str, reply_to: int | None = None, files: list[str] | None = None) -> dict[str, Any]:
        sender = self._require_bound(caller)
        if not body.strip():
            raise RelayError("message is empty")
        try:
            return self._post(sender, channel, body, reply_to, files)
        except Forbidden as e:
            if getattr(e, "audit", None):
                with self.tx() as c:
                    self._audit(c, sender, "mention.refused", e.audit)
            raise

    def _post(self, sender: str, channel: str, body: str, reply_to: int | None = None, files: list[str] | None = None) -> dict[str, Any]:
        with self.tx() as c:
            row = self._channel_row(c, channel)
            if row["archived_at"] is not None:
                raise RelayError(f"#{row['name']} is archived: its history stays readable, but it takes no new posts")
            cid = row["id"]
            self._require(c, sender, "channel.view", cid, what=f"reading #{row['name']}")
            self._require(c, sender, "channel.post", cid, what=f"posting in #{row['name']}")
            targets = self._channel_targets(c, cid, body, sender, row["name"])
            if (parent := self._check_reply_to(c, sender, cid, reply_to)) is not None:
                # A reply reaches the author of the post it answers, like an @mention.
                author = c.execute("SELECT sender_id FROM messages WHERE id = ?", (parent,)).fetchone()["sender_id"]
                if author != sender and author not in targets and self._allowed(c, author, "channel.view", cid):
                    self._require(c, sender, "mention.user", cid, what="a reply to someone's post")
                    targets[author] = "reply"
            msg = self._insert_message(c, cid, sender, body, "normal", reply_to=reply_to, files=files)
            for pid, why in targets.items():
                granted, reason = self._grant(c, pid, "immediate", sender, configured=why in CONFIGURED_REASONS)
                c.execute(
                    "INSERT INTO mentions (message_id, participant_id, granted_delivery, downgrade_reason, reason)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (msg["id"], pid, granted, reason, why),
                )
                if granted == "immediate":
                    self._add_wake(c, pid, msg["id"], sender, "mention")
            self._decorate(c, [msg])
        self._emit("message", msg)
        return {"message": msg, "channel": row["name"]}

    def _channel_targets(self, c: Any, cid: int, body: str, sender: str, channel_name: str = "") -> dict[str, str]:
        """Who a channel post reaches beyond the channel itself, with one reason each (the
        first that applies): an @mention by name, an @group, an @role, @here, the channel's
        always-receive agents, then, for an always-send sender, every online agent. Only
        participants who can see the channel. Each gets it as immediate where it can, else
        in its inbox. Mentions in code, quotes or escaped (\\@name) don't count."""
        text = live_text(body)
        targets = {pid: "mention" for pid in self._mention_targets(c, text, sender)}
        if targets:
            self._require(c, sender, "mention.user", cid, what="an @mention")
        for pid, why in self._broad_targets(c, cid, text, sender, channel_name).items():
            targets.setdefault(pid, why)
        receive = self.channel_setting(c, cid, "receive_immediate")
        send = self.channel_setting(c, cid, "send_immediate")
        if receive or sender in send:
            now = _now()
            agents = {r["id"]: r for r in c.execute(
                "SELECT * FROM participants WHERE kind = 'agent' AND archived_at IS NULL AND id != ?", (sender,))}
            for pid in receive:
                if pid in agents:
                    targets.setdefault(pid, "always_receive")
            if sender in send:
                for pid, row in agents.items():
                    if self._is_online(row, now):
                        targets.setdefault(pid, "always_send")
        return {pid: why for pid, why in targets.items() if self._allowed(c, pid, "channel.view", cid)}

    def delete_participants(self, ids: list[str]) -> dict[str, int]:
        """Delete agents for good, with their DMs, the messages they sent and everything
        that points at them. Refuses the operator, apps, and agents that are
        online. A handle an agent claimed stays reserved (owner cleared)."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return {"participants": 0, "messages": 0, "conversations": 0}
        marks = ",".join("?" * len(ids))
        now = _now()
        with self.tx() as c:
            rows = {r["id"]: r for r in c.execute(f"SELECT * FROM participants WHERE id IN ({marks})", ids)}
            for pid in ids:
                row = rows.get(pid)
                if row is None:
                    raise NotFound(f"no participant {pid!r}")
                if row["kind"] != "agent":
                    raise RelayError(f"{pid} is not an agent; only agents can be deleted")
                if row["archived_at"] is None and self._is_online(row, now):
                    raise RelayError(f"{pid} is online")
            convs = [r["id"] for r in c.execute(
                f"SELECT DISTINCT conversation_id AS id FROM conversation_members WHERE participant_id IN ({marks})"
                " AND conversation_id IN (SELECT id FROM conversations WHERE kind = 'dm')", ids)]
            cmarks = ",".join("?" * len(convs)) or "NULL"
            msgs = [r["id"] for r in c.execute(
                f"SELECT id FROM messages WHERE sender_id IN ({marks}) OR conversation_id IN ({cmarks})", [*ids, *convs])]
            mmarks = ",".join("?" * len(msgs)) or "NULL"
            c.execute(f"DELETE FROM mentions WHERE message_id IN ({mmarks}) OR participant_id IN ({marks})", [*msgs, *ids])
            c.execute(f"DELETE FROM wakes WHERE message_id IN ({mmarks}) OR participant_id IN ({marks})"
                      f" OR sender_id IN ({marks})", [*msgs, *ids, *ids])
            for table in ("message_acks", "ack_history"):
                c.execute(f"DELETE FROM {table} WHERE message_id IN ({mmarks}) OR participant_id IN ({marks})", [*msgs, *ids])
            c.execute(f"DELETE FROM pins WHERE message_id IN ({mmarks})", msgs)
            of = f"FROM files WHERE message_id IN ({mmarks}) OR uploader_id IN ({marks})"
            files = [r["id"] for r in c.execute(f"SELECT id {of}", [*msgs, *ids])]
            c.execute(f"DELETE {of}", [*msgs, *ids])
            c.execute(f"DELETE FROM messages WHERE id IN ({mmarks})", msgs)
            c.execute(f"DELETE FROM read_state WHERE participant_id IN ({marks}) OR conversation_id IN ({cmarks})",
                      [*ids, *convs])
            c.execute(f"DELETE FROM conversation_members WHERE participant_id IN ({marks})"
                      f" OR conversation_id IN ({cmarks})", [*ids, *convs])
            c.execute(f"DELETE FROM conversations WHERE id IN ({cmarks})", convs)
            for table in ("harness_sessions", "shims", "pending_bindings", "keep_active", "attention_requests", "attention_reminders"):
                c.execute(f"DELETE FROM {table} WHERE participant_id IN ({marks})", ids)
            c.execute(f"UPDATE handles SET participant_id = NULL WHERE participant_id IN ({marks})", ids)
            self._strip_from_channel_lists(c, ids)
            c.execute(f"DELETE FROM participants WHERE id IN ({marks})", ids)
        for fid in files:
            (self.files_dir / fid).unlink(missing_ok=True)
        self._emit("participants", {})
        return {"participants": len(ids), "messages": len(msgs), "conversations": len(convs)}

    # -- settings -------------------------------------------------------------

    def _mention_targets(self, c: Any, body: str, sender: str) -> list[str]:
        """Participants a post @mentions, by username or ID, in order. Case-insensitive, whole names only."""
        if "@" not in body:
            return []
        low = body.lower()
        found: list[tuple[int, str]] = []
        for r in c.execute("SELECT id, username FROM participants WHERE archived_at IS NULL"):
            for name in filter(None, (r["id"], r["username"])):
                needle = "@" + name.lower()
                i = low.find(needle)
                while i != -1:
                    end = i + len(needle)
                    if (i == 0 or not _WORD.match(low[i - 1])) and (end == len(low) or not _WORD.match(low[end])):
                        found.append((i, r["id"]))
                    i = low.find(needle, i + 1)
        return list(dict.fromkeys(pid for _, pid in sorted(found) if pid != sender))

    def _decorate(self, c: Any, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Add each message's mentions and its sender's display name."""
        if not msgs:
            return msgs
        ids = [m["id"] for m in msgs]
        marks = ",".join("?" * len(ids))
        by_msg: dict[int, list[dict[str, Any]]] = {}
        for r in c.execute(
            f"SELECT mn.*, mn.reason AS mention_reason, p.username, p.application, p.description,"
            f" p.model, p.kind, p.harness, p.id AS pid FROM mentions mn JOIN participants p ON p.id = mn.participant_id"
            f" WHERE mn.message_id IN ({marks}) ORDER BY mn.rowid",
            ids,
        ):
            by_msg.setdefault(r["message_id"], []).append({
                "participant_id": r["participant_id"],
                "display_name": self.display_name({**dict(r), "id": r["pid"]}),
                "granted_delivery": r["granted_delivery"],
                "downgrade_reason": r["downgrade_reason"],
                "reason": r["mention_reason"],
            })
        senders = {m["sender_id"] for m in msgs}
        names = {
            r["id"]: self.display_name(r)
            for r in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(senders))})", list(senders))
        }
        recent = _now() - WAKE_CONFIRM_WAIT
        transport = {(r["message_id"], r["participant_id"]): "waiting" if (
            r["transport_state"] == "uncertain" and not r["transport_detail"] and (r["transport_at"] or 0) > recent
        ) else r["transport_state"] for r in c.execute(
            f"SELECT message_id, participant_id, transport_state, transport_detail, transport_at FROM wakes WHERE message_id IN ({marks})"
            f" AND kind != 'ack' AND transport_state IS NOT NULL ORDER BY id", ids)}
        for mid, mentions in by_msg.items():
            for x in mentions:
                x["transport_state"] = transport.get((mid, x["participant_id"]))
        acks: dict[int, list[dict[str, Any]]] = {}
        past: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for r in c.execute(f"SELECT * FROM ack_history WHERE message_id IN ({marks}) ORDER BY id", ids):
            past.setdefault((r["message_id"], r["participant_id"]), []).append({"status": r["status"], "at": r["at"]})
        for r in c.execute(f"SELECT * FROM message_acks WHERE message_id IN ({marks}) ORDER BY at", ids):
            acks.setdefault(r["message_id"], []).append({"participant_id": r["participant_id"], "status": r["status"], "note": r["note"], "at": r["at"],
                                                         "history": past.get((r["message_id"], r["participant_id"]), [])})
        files = self.files_of(ids)
        for m in msgs:
            m["mentions"] = by_msg.get(m["id"], [])
            m["acks"] = acks.get(m["id"], [])
            m["files"] = files.get(m["id"], [])
            m["wake_states"] = {pid: st for (mid, pid), st in transport.items() if mid == m["id"]}
            m["sender_name"] = names.get(m["sender_id"], m["sender_id"])
        return msgs

    def _first_unread_dm(self, c: Any, pid: str, cid: int) -> int | None:
        return c.execute("SELECT MIN(id) FROM messages WHERE conversation_id = ? AND sender_id != ? AND id > COALESCE((SELECT"
                         " last_read_message_id FROM read_state WHERE participant_id = ? AND conversation_id = ?), 0)",
                         (cid, pid, pid, cid)).fetchone()[0]

    def _advance_cursor(self, c: Any, pid: str, cid: int, message_id: int) -> None:
        """`pid` has now seen `cid` up to `message_id` (never moves back)."""
        c.execute(
            "INSERT INTO read_state (participant_id, conversation_id, last_read_message_id) VALUES (?, ?, ?)"
            " ON CONFLICT DO UPDATE SET last_read_message_id = MAX(last_read_message_id, excluded.last_read_message_id)",
            (pid, cid, message_id),
        )

    def channel_unread_counts(self, pid: str) -> dict[int, int]:
        """Per visible channel, posts by others after `pid`'s read cursor (stable channel IDs, so a
        rename keeps it)."""
        with self.tx() as c:
            out = {}
            for cid in self.can_view_channel_ids(c, pid):
                out[cid] = c.execute(
                    "SELECT COUNT(*) FROM messages m LEFT JOIN read_state r ON r.conversation_id = m.conversation_id"
                    " AND r.participant_id = ? WHERE m.conversation_id = ? AND m.sender_id != ?"
                    " AND m.id > COALESCE(r.last_read_message_id, 0)", (pid, cid, pid)).fetchone()[0]
            return out

    def _unread_rows(self, c: Any, me: str) -> list[Any]:
        """Unread DMs and unread mentions of `me`, oldest first; `channel` is set for mentions."""
        dms = c.execute(
            """
            SELECT m.*, NULL AS channel, NULL AS reason FROM messages m
            JOIN conversation_members cm ON cm.conversation_id = m.conversation_id AND cm.participant_id = ?
            LEFT JOIN read_state r ON r.conversation_id = m.conversation_id AND r.participant_id = ?
            WHERE m.sender_id != ? AND m.id > COALESCE(r.last_read_message_id, 0)
            """,
            (me, me, me),
        ).fetchall()
        mentions = c.execute(
            """
            SELECT m.*, conv.name AS channel, mn.reason AS reason FROM mentions mn
            JOIN messages m ON m.id = mn.message_id
            JOIN conversations conv ON conv.id = m.conversation_id
            WHERE mn.participant_id = ? AND mn.read_at IS NULL
            """,
            (me,),
        ).fetchall()
        # Checked again when read: access may have been taken away since the post.
        visible: dict[int, bool] = {}
        for r in mentions:
            if r["conversation_id"] not in visible:
                visible[r["conversation_id"]] = self._allowed(c, me, "channel.view", r["conversation_id"])
        mentions = [r for r in mentions if visible[r["conversation_id"]]]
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
            dms = []
            for r in rows:
                if r["channel"] is None:
                    m = self._message_dict(r)
                    m["channel"] = None
                    dms.append(m)
            self._decorate(c, dms)
            # Unread channel posts: one entry per channel, a transcript from the first unread
            # post on, after earlier context (see _channel_transcript).
            firsts: dict[int, int] = {}
            for r in rows:
                if r["channel"] is not None:
                    firsts.setdefault(r["conversation_id"], r["id"])
            me_row = c.execute("SELECT * FROM participants WHERE id = ?", (me,)).fetchone()
            channels = [(first, {"channel": f"#{next(r['channel'] for r in rows if r['conversation_id'] == cid)}",
                                 "transcript": self._channel_transcript(c, me_row, cid, first)})
                        for cid, first in firsts.items()]
        out = [(m["id"], m) for m in dms] + channels
        return [m for _, m in sorted(out, key=lambda x: x[0])]

    def _mark_mentions_read(self, c: Any, me: str, message_ids: list[int]) -> None:
        if message_ids:
            c.execute(
                f"UPDATE mentions SET read_at = ? WHERE participant_id = ? AND read_at IS NULL"
                f" AND message_id IN ({','.join('?' * len(message_ids))})",
                (_now(), me, *message_ids),
            )

    def _who(self, p: Any) -> str:
        """How a notice names a participant: @username plus the ID, or just the ID without one."""
        if p is None:
            return "someone"
        if p["kind"] == "human":
            return f"{self.display_name(p)}, your operator"
        name = agent_name(p)
        return name if p["id"] in name else f"{name} ({p['id']})"

    def inbox_notice(self, harness: str, session_id: str, turn: bool = False, start: bool = False,
                     split: bool = False) -> dict[str, Any]:
        """What a harness hook should tell the agent at a pause: new unread DMs, by sender.

        Each message is mentioned once. Only the count is shown; the agent reads the
        messages with get_unread_messages, which is what marks them read. Anything said
        starts with the recipient's identity line. `turn` (a prompt was submitted) is when
        an unnamed agent is asked to choose a username; `start` (session start, resume,
        clear, compaction) always gets the identity line, to refresh it. `split` gives failed wakes
        and the reminder about its current activity as texts of their own: relay-bridge keeps one notice per kind until the agent sees it, and
        a newer unread notice must not replace a failure, which is told once. It also always gives the
        open attention request as `waiting`, which relay-bridge keeps ready for the start of the next turn.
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
            if turn:  # a prompt was submitted: the agent is taking a turn
                c.execute("UPDATE participants SET turn_busy_at = ?, active_at = ? WHERE id = ?", (_now(), _now(), me))
            elif not split and not start:  # a hook runs at the agent's own actions; relay-bridge asks all the time
                c.execute("UPDATE participants SET active_at = ? WHERE id = ?", (_now(), me))
            reminder = None if start else self._activity_reminder(
                c, row, acting=turn or not split or bool(row["turn_busy_at"]),
                turn_since=None if turn else row["turn_busy_at"], harness=harness)
            waiting = self._attention_reminder(c, me) if turn or split else None
            if waiting and not split:
                reminder = "\n\n".join(filter(None, [waiting, reminder]))
            ask = turn and self._wants_name(row)
            if ask:
                c.execute("UPDATE participants SET name_prompts = name_prompts + 1 WHERE id = ?", (me,))
            extra = [self.naming_request(harness)] if ask else []
            failed = self._wake_failures(c, me)
            owed = self._untold_acks(c, me, waking=False)
            receipts = self._tell_acks(c, me, owed, _now()) if owed else None
            if receipts:
                receipts += "\n\n" + agentview.tools(agentview.receipt_guide(self, me, owed), harness)
            if dismissed := self._untold_dismissals(c, me, waking=False):
                receipts = "\n\n".join(filter(None, [receipts, self._tell_dismissals(c, me, dismissed, _now()),
                                                     agentview.tools(agentview.DISMISSED_GUIDE, harness)]))
            if start and (note := self.stale_task_note(c, me)):
                extra.append(note)
            rows = self._unread_rows(c, me)
            fresh = [r for r in rows if r["id"] > row["notified_message_id"]]  # not mentioned before
            if fresh:
                c.execute("UPDATE participants SET notified_message_id = ? WHERE id = ?", (fresh[-1]["id"], me))
            counts: dict[tuple[str, str | None, bool], int] = {}
            for r in rows:
                key = (r["sender_id"], r["channel"], r["reason"] in (None, *MENTION_REASONS))
                counts[key] = counts.get(key, 0) + 1
            ids = sorted({pid for pid, _, _ in counts})
            senders = {
                p["id"]: p for p in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(ids))})", ids)
            }

        more: dict[str, Any] = {}
        identity = self.context_packet(me, identity_only=True) + "\n\n"
        if failed:
            text = (agentjson if self.text_format == "json" else agentview).failed_wakes(self, me, failed)
            if split:
                more["failures"] = identity + text
            else:
                extra.append(text)
        if receipts:
            if split:  # in the same slot as failures: relay-bridge keeps each of those until it is seen
                more["failures"] = (more["failures"] + "\n\n" if failed else identity) + receipts
            else:
                extra.append(receipts)
        if waiting and split:
            more["waiting"] = identity + waiting
        if reminder:
            if split:
                more["activity"] = identity + reminder
            else:
                extra.append(reminder)
        # A session start gets the whole context; later notices only say who the agent is.
        if not (fresh or extra or start):
            return {"context": None, "new": 0, "unread": len(rows), **more}
        said = [self.context_packet(me, identity_only=not start)]
        if fresh:
            what = []
            for (pid, channel, mentioned), n in counts.items():
                s = "s" if n != 1 else ""
                kind = f"direct message{s} from" if channel is None else f"mention{s} in #{channel} by" if mentioned \
                    else f"post{s} in #{channel} by"
                what.append(f"{n} {kind} {self._who(senders.get(pid))}")
            addressed = any(channel is None or mentioned for (_, channel, mentioned) in counts)
            listed = " and ".join(filter(None, [", ".join(what[:-1]), what[-1]]))
            it = "it" if len(rows) == 1 else "them"
            said += [agentview.tools(f"You have {listed} waiting. " + (
                f"Read {it} with {{tool:get_unread_messages}} before you go on. A message sent to you can change what"
                " you should do." if addressed else f"Read {it} with {{tool:get_unread_messages}}."), harness)]
        if start and fresh:
            # The notice goes before the context here, as a plain sentence. Under a heading, as a list
            # after the context, Haiku read the message in 13 of 24 runs; like this, in 54 of 56.
            said = said[1:] + said[:1]
        return {"context": "\n\n".join([*said, *extra]), "new": len(fresh), "unread": len(rows), **more}

    def wake_check(self, harness: str, session_id: str, transport: str = "listener") -> dict[str, Any]:
        """One poll of a session's wake transport: relay-bridge's long poll, or an external agent's
        connection (external.py).

        Records that the transport is there, and hands out the DMs and channel
        posts waiting for this conversation as one Relay prompt, each once. Ones already
        read some other way are dropped. While the agent is taking a turn (its harness
        reports turns ending), everything waits, and goes out as one prompt once the turn
        ends. Channel posts come as a transcript with earlier context, and count as read.
        `current` turns false once the session has ended, which tells the poller to stop.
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
            if row["turn_events"] and row["turn_busy_at"] is not None and now - row["turn_busy_at"] < TURN_HOLD:
                return {"current": True, "wake": None, "held": True}
            unread = self._unread_rows(c, me)
            unread_ids = {r["id"] for r in unread}
            receipts = self._untold_acks(c, me, waking=True)
            owed = {(r["message_id"], r["participant_id"]) for r in receipts}
            dismissed = self._untold_dismissals(c, me, waking=True)
            live = []
            for w in c.execute(
                "SELECT * FROM wakes WHERE participant_id = ? AND state = 'pending' ORDER BY id", (me,)
            ).fetchall():
                current = (bool(dismissed) if w["kind"] == "attention" else (w["message_id"], w["sender_id"]) in owed if w["kind"] == "ack"
                           else w["message_id"] in unread_ids)
                state = "sent" if current else "dropped"
                c.execute("UPDATE wakes SET state = ?, sent_at = ? WHERE id = ?", (state, now, w["id"]))
                if state == "sent":
                    # A listener hook prints the wake into the session as it gets it; a Bridge
                    # delivery reports its receipt afterwards (record_delivery).
                    c.execute("UPDATE wakes SET transport = ?, transport_state = ? WHERE id = ?",
                              (transport, "delivered" if transport == "listener" else None, w["id"]))
                if state == "sent":
                    live.append(w)
            if not live:
                return {"current": True, "wake": None}
            c.execute("UPDATE participants SET wake_outstanding = 1 WHERE id = ?", (me,))
            if row["turn_events"]:  # the woken turn: hold further wakes until it ends
                c.execute("UPDATE participants SET turn_busy_at = ? WHERE id = ?", (now, me))
            ids = sorted({w["sender_id"] for w in live})
            senders = {
                p["id"]: p for p in c.execute(f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(ids))})", ids)
            }
            parts, guides = [], []
            dms: dict[str, list[int]] = {}
            for w in live:
                if w["kind"] == "dm":
                    dms.setdefault(w["sender_id"], []).append(w["message_id"])
            if dms and self.text_format == "json":
                parts.append(agentjson.new_dms(self, me, dms))
            for sender, mids in dms.items() if self.text_format != "json" else ():
                many = len(mids) > 1
                parts.append(f"## New direct message{'s' if many else ''}\n\n" + agentview.fields(
                    ("From", self._who(senders.get(sender))), (f"Message ID{'s' if many else ''}", ", ".join(map(str, mids)))))
            if dms:
                many = sum(map(len, dms.values())) > 1
                guides.append(f"Read the message{'s' if many else ''} using {{tool:get_unread_messages}}. "
                              + agentview.dm_guide({s: ids for s, ids in dms.items()}))
            # Every channel with a live wake: the whole unread stretch, with earlier context.
            woken = {w["message_id"] for w in live if w["kind"] == "mention"}
            firsts: dict[int, int] = {}
            for r in unread:
                if r["channel"] is not None and (r["conversation_id"] in firsts or r["id"] in woken):
                    firsts.setdefault(r["conversation_id"], r["id"])
            for r in unread:  # an earlier unread post in a woken channel starts the stretch
                if r["channel"] is not None and r["conversation_id"] in firsts:
                    firsts[r["conversation_id"]] = min(firsts[r["conversation_id"]], r["id"])
            names = []
            for cid, first in sorted(firsts.items(), key=lambda x: x[1]):
                names.append("#" + c.execute("SELECT name FROM conversations WHERE id = ?", (cid,)).fetchone()["name"])
                parts.append(("## New channel messages\n\n" if len(names) == 1 else "") + self._channel_transcript(c, row, cid, first))
            if names:
                guides.append(agentview.channel_guide(names))
            if receipts:  # every one that is owed goes along, whatever started this wake
                parts.append(self._tell_acks(c, me, receipts, now))
                guides.append(agentview.receipt_guide(self, me, receipts))
            if dismissed:
                parts.append(self._tell_dismissals(c, me, dismissed, now))
                guides.append(agentview.DISMISSED_GUIDE)
        wake = "\n\n".join([self.context_packet(me), *parts, "### What to do next",
                            *(agentview.tools(g, harness) for g in guides)])
        return {"current": True, "wake": wake, "count": len(live), "participant_id": me,
                "message_ids": [w["message_id"] for w in live if w["message_id"] is not None], "wake_ids": [w["id"] for w in live], "senders": ids}

    def record_delivery(self, harness: str, session_id: str, wake_ids: list[int], delivery_id: str | None,
                        state: str, detail: str = "", turn_started: bool = False,
                        transport: str | None = None) -> dict[str, Any]:
        """How a batch of handed-out wakes travelled: a Harness Bridge delivery (its ID and receipt
        state, reported again as it changes) or the listener hook (state "delivered" at hand-out).

        A failed delivery puts the channel posts it carried back to unread for that agent (DMs
        stay unread until fetched anyway), so its next notice and get_unread_messages show them.
        Nothing is sent again by another path: uncertain stays uncertain until the Bridge says."""
        if state not in TRANSPORT_STATES:
            raise RelayError(f"state is one of {', '.join(TRANSPORT_STATES)}")
        with self.tx() as c:
            row = c.execute("SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?",
                            (harness, session_id)).fetchone()
            if row is None:
                raise NotFound("unknown session")
            pid = row["participant_id"]
            ids = [int(i) for i in wake_ids] or [r["id"] for r in c.execute(
                "SELECT id FROM wakes WHERE participant_id = ? AND delivery_id = ?", (pid, delivery_id))]
            if not ids:
                return {"updated": 0}
            marks = ",".join("?" * len(ids))
            if turn_started:
                c.execute(f"UPDATE wakes SET turn_started_at = COALESCE(turn_started_at, ?) WHERE participant_id = ? AND id IN ({marks})",
                          (_now(), pid, *ids))
            wakes = c.execute(f"SELECT * FROM wakes WHERE participant_id = ? AND id IN ({marks})", (pid, *ids)).fetchall()
            c.execute(f"UPDATE wakes SET transport = ?, delivery_id = COALESCE(?, delivery_id), transport_state = ?,"
                      f" transport_detail = ?, transport_at = ? WHERE participant_id = ? AND id IN ({marks})",
                      (transport or ("bridge" if delivery_id else "listener"), delivery_id, state, detail[:300], _now(), pid, *ids))
            if state == "failed":
                for sent_at in {w["sent_at"] for w in wakes if w["sent_at"]}:
                    self._untell_acks(c, pid, sent_at)
                    self._untell_dismissals(c, pid, sent_at)
                for w in wakes:
                    if w["kind"] != "mention" or w["sent_at"] is None:
                        continue
                    # Only what this wake marked read (not a fetch since then).
                    c.execute("UPDATE mentions SET read_at = NULL WHERE participant_id = ? AND read_at <= ? AND message_id IN"
                              " (SELECT id FROM messages WHERE conversation_id = (SELECT conversation_id FROM messages WHERE id = ?)"
                              " AND id >= ?)", (pid, w["sent_at"] + 5, w["message_id"], w["message_id"]))
                    cid = c.execute("SELECT conversation_id FROM messages WHERE id = ?", (w["message_id"],)).fetchone()[0]
                    c.execute("UPDATE read_state SET last_read_message_id = ? WHERE participant_id = ? AND conversation_id = ?"
                              " AND last_read_message_id >= ?", (w["message_id"] - 1, pid, cid, w["message_id"]))
                # No turn came of it, so later wakes needn't wait for one to end (unless a real one began).
                c.execute("UPDATE participants SET wake_outstanding = 0, notified_message_id = 0,"
                          " turn_busy_at = CASE WHEN turn_busy_at <= ? THEN NULL ELSE turn_busy_at END WHERE id = ?",
                          (max((w["sent_at"] or 0 for w in wakes), default=0), pid))
        self._emit("delivery", {"participant_id": pid, "state": state})
        return {"updated": len(wakes)}

    # -- channel transcripts -------------------------------------------------------

    def _channel_transcript(self, c: Any, me_row: Any, cid: int, first_id: int) -> str:
        """New posts in a channel from `first_id` on, after up to the configured number of
        earlier posts from the configured minutes before it, each with its ID and time.
        Marks the agent's mentions in the stretch read."""
        me = me_row["id"]
        name = c.execute("SELECT name FROM conversations WHERE id = ?", (cid,)).fetchone()["name"]
        first = c.execute("SELECT * FROM messages WHERE id = ?", (first_id,)).fetchone()
        limit = self.channel_setting(c, cid, "context_messages")
        minutes = self.channel_setting(c, cid, "context_minutes")
        previous = list(reversed(c.execute(
            "SELECT * FROM messages WHERE conversation_id = ? AND id < ? AND created_at >= ? ORDER BY id DESC LIMIT ?",
            (cid, first_id, first["created_at"] - minutes * 60, limit),
        ).fetchall())) if limit and minutes else []
        new = c.execute("SELECT * FROM messages WHERE conversation_id = ? AND id >= ? ORDER BY id",
                        (cid, first_id)).fetchall()
        hidden = max(0, len(new) - NEW_CAP)
        new = new[hidden:]
        addressed = {r["message_id"] for r in c.execute(
            "SELECT message_id FROM mentions WHERE participant_id = ? AND reason IN ('mention', 'group', 'role', 'here')"
            " AND message_id >= ?",
            (me, first_id))}
        others = sum(1 for m in new if m["sender_id"] != me) + hidden
        if self.text_format == "json":
            text = agentjson.transcript(self, me, cid, name, previous, new, hidden, others)
            self._stretch_read(c, me, cid, first_id, new)
            return text
        parents = [m["reply_to"] for m in [*previous, *new] if m["reply_to"]]
        answers_you = {r["id"] for r in c.execute(
            f"SELECT id FROM messages WHERE sender_id = ? AND id IN ({','.join('?' * len(parents))})", (me, *parents))}
        ids = sorted({r["sender_id"] for r in [*previous, *new]})
        people = {p["id"]: p for p in c.execute(
            f"SELECT * FROM participants WHERE id IN ({','.join('?' * len(ids))})", ids)} if ids else {}

        tz = self.timezone()
        shown = [m["id"] for m in [*previous, *new]]
        files = self.files_of(shown)
        acks: dict[int, list[str]] = {}
        for r in c.execute(f"SELECT a.*, a.at AS acked_at, a.status AS ack_status, p.* FROM message_acks a JOIN participants p ON p.id = a.participant_id"
                           f" WHERE a.message_id IN ({','.join('?' * len(shown))}) ORDER BY a.at", shown):
            acks.setdefault(r["message_id"], []).append("\n" + agentview.ack_line(
                "you" if r["participant_id"] == me else self._who(r), r["acked_at"], tz, r["note"], r["ack_status"]))

        def line(m: Any) -> str:
            p = people.get(m["sender_id"])
            who = "you" if m["sender_id"] == me else agent_name(p) if p else m["sender_id"]
            head = [str(m["id"]), agentview.clock(m["created_at"], tz), who]
            if m["id"] in addressed:
                head.append("mentions you")
            if m["reply_to"]:
                head.append(f"replies to your message {m['reply_to']}" if m["reply_to"] in answers_you
                            else f"replies to message {m['reply_to']}")
            return agentview.message(head, m["body"]) + agentview.file_lines(files.get(m["id"], []), me_row["harness"]) + "".join(acks.get(m["id"], []))

        out = [f"### #{name} · {others} new message{'s' if others != 1 else ''}"]
        if previous:
            out += ["#### Earlier messages, for context", *map(line, previous)]
        out += ["#### New messages"]
        if hidden:
            out += [agentview.tools(f"{hidden} earlier new message{'s are' if hidden != 1 else ' is'} not shown. Call"
                                    f" {{tool:get_conversation_history}} with before set to {new[0]['id']} to read"
                                    f" {'them' if hidden != 1 else 'it'}.", me_row["harness"])]
        out += map(line, new)
        self._stretch_read(c, me, cid, first_id, new)
        return "\n\n".join(out)

    def _stretch_read(self, c: Any, me: str, cid: int, first_id: int, new: list[Any]) -> None:
        c.execute("UPDATE mentions SET read_at = ? WHERE participant_id = ? AND read_at IS NULL AND message_id IN"
                  " (SELECT id FROM messages WHERE conversation_id = ? AND id >= ?)", (_now(), me, cid, first_id))
        if new:
            self._advance_cursor(c, me, cid, new[-1]["id"])

    def turn_event(self, harness: str, session_id: str, state: str) -> dict[str, Any]:
        """A harness reports a turn starting or ending (end: Claude Code and Codex Stop,
        Vibe post_agent, Pi agent_end). Wakes wait while a turn is under way."""
        with self.tx() as c:
            row = c.execute("SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?",
                            (harness, session_id)).fetchone()
            if row is None:
                return {"ok": False}
            if state == "start":
                c.execute("UPDATE participants SET turn_busy_at = ?, active_at = ? WHERE id = ?", (_now(), _now(), row["participant_id"]))
            else:
                c.execute("UPDATE participants SET turn_busy_at = NULL, turn_events = 1, active_at = ? WHERE id = ?",
                          (_now(), row["participant_id"]))
        return {"ok": True}

    def history(self, caller: Caller, with_: str, limit: int = 50, before: int | None = None) -> list[dict[str, Any]]:
        """Messages in a DM with `with_` (a participant ID or @username) or a channel (`#name`), newest last;
        with `before`, only those older than that message ID."""
        me = self._require_bound(caller)
        msgs = self.conversation_messages(me, with_, limit, before)
        if with_.startswith("#"):
            with self.tx() as c:
                self._mark_mentions_read(c, me, [m["id"] for m in msgs])
                if msgs and before is None:  # the newest posts were fetched
                    self._advance_cursor(c, me, msgs[-1]["conversation_id"], msgs[-1]["id"])
        elif msgs and before is None:
            with self.tx() as c:  # read, if that is all there was to read
                first = self._first_unread_dm(c, me, msgs[-1]["conversation_id"])
                if first is not None and first >= msgs[0]["id"]:
                    self._advance_cursor(c, me, msgs[-1]["conversation_id"], msgs[-1]["id"])
        return msgs

    def conversation_messages(self, viewer: str, with_: str, limit: int = 50,
                              before: int | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self.db.lock:
            c = self.db.conn
            if with_.startswith("#"):
                cid: int | None = self._channel(c, with_)
                self._require(c, viewer, "channel.view", cid, what=with_)
            else:
                other = self._named(with_)
                self.get_participant(other)
                cid = self._dm(c, viewer, other, create=False)
            if cid is None:
                return []
            rows = c.execute(
                "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? AND id < ? ORDER BY id DESC LIMIT ?)"
                " ORDER BY id",
                (cid, before or 2**62, limit),
            ).fetchall()
            return self._decorate(c, [self._message_dict(r) for r in rows])

    # -- operator actions and views (web UI) ---------------------------------

    @_changes_presence
    def set_profile(self, participant_id: str, application: str | None = None, responsibilities: str | None = None,
                    actor: str = HUMAN_ID) -> dict[str, Any]:
        """The operator sets what an agent works on: Application (the project) and Responsibilities (its
        current scope). None leaves a field; an empty string clears it. Leads will set these for
        their own team (step 9)."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
            if row is None:
                raise NotFound(f"no participant {participant_id!r}")
            lead = c.execute("SELECT lead_id FROM team_members WHERE member_id = ? AND retired_at IS NULL",
                             (participant_id,)).fetchone()
            if actor != HUMAN_ID and not (lead is not None and lead["lead_id"] == actor):
                raise Forbidden(f"only {OPERATOR}, or the agent's team lead, sets its application and responsibilities")
            before = {"application": row["application"], "responsibilities": row["responsibilities"]}
            if application is not None:
                application = one_line(application)[:80]
                c.execute("UPDATE participants SET application = ? WHERE id = ?", (application, participant_id))
            if responsibilities is not None:
                responsibilities = one_line(responsibilities)[:300]
                c.execute("UPDATE participants SET responsibilities = ?, responsibilities_source = ? WHERE id = ?",
                          (responsibilities, ("operator" if actor == HUMAN_ID else "lead") if responsibilities else None,
                           participant_id))
            self._audit(c, actor, "participant.profile", {"participant": participant_id, "before": before,
                                                          "after": {"application": application, "responsibilities": responsibilities}})
        return self.get_participant(participant_id)

    def applications(self) -> list[str]:
        return [r["application"] for r in self._all(
            "SELECT DISTINCT application FROM participants WHERE application IS NOT NULL AND application != ''"
            " ORDER BY lower(application)")]

    def set_model(self, harness: str, session_id: str, model: str) -> dict[str, Any]:
        """The harness reports the model a session uses now."""
        with self.tx() as c:
            changed = bool(model) and c.execute(
                "UPDATE participants SET model = ? WHERE model != ? AND id ="
                " (SELECT participant_id FROM harness_sessions WHERE harness = ? AND session_id = ?)",
                (model, model, harness, session_id)).rowcount > 0
        if changed:
            self._emit("participants", {})
        return {"changed": changed}

    def switchboard_inventory(self, host: str, sessions: list[dict[str, Any]]) -> dict[str, Any]:
        """One host's Switchboard sessions: profiles and Codex threads, then the teammate launches, stops and
        attention requests that host should carry out (keeping sessions alive is Switchboard's own job)."""
        changed = self.apply_switchboard_sessions(host, sessions)
        return {"changed": changed, **self.team_requests(host, sessions), "attention": self.attention_changes(host, sessions)}

    def apply_switchboard_sessions(self, host: str, sessions: list[dict[str, Any]]) -> int:
        """Record which Switchboard session, profile and folder each participant runs in.

        The conversation Switchboard says a terminal shows settles it. For the rest, a
        Switchboard session reports the PID it launched. That is the harness PID a
        bound shim knows, or (when the harness sits behind wrappers, like Vibe under
        Switchboard's delivery adapter) one of the processes above the session-start
        hook; the nearest one wins. Only online participants are matched by PID, since PIDs
        get reused. What was recorded stays after it goes offline. Returns how many participants changed.
        """
        by_pid = {s["pid"]: s for s in sessions if s.get("pid") and s.get("status", "running") == "running"}
        # First follow conversation switches, so a resumed conversation is matched in this pass.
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
            for sb in by_pid.values():
                conv = sb.get("conversation") or {}
                r = c.execute(
                    "SELECT p.* FROM harness_sessions h JOIN participants p ON p.id = h.participant_id"
                    " WHERE h.harness = ? AND h.session_id = ? AND p.host = ?",
                    (SWITCHBOARD_HARNESSES.get(conv.get("harness") or ""), conv.get("id"), host),
                ).fetchone()
                if r is not None:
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
                new = (
                    sb.get("id"),
                    sb.get("agent"),
                    sb.get("cwd") or r["sb_cwd"],
                )
                old = (r["sb_session_id"], r["sb_agent"], r["sb_cwd"])
                if new != old:
                    c.execute(
                        "UPDATE participants SET sb_session_id = ?, sb_agent = ?, sb_cwd = ? WHERE id = ?",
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
                       COUNT(m.id) AS message_count, MIN(m.id) AS first_message_id,
                       (SELECT COUNT(*) FROM pins WHERE pins.conversation_id = conv.id) AS pin_count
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
                "topic": r["topic"] or "",
                "archived": r["archived_at"] is not None,
                "members": sorted(members.get(r["id"], [])),
                "last_message_id": r["last_message_id"],
                "last_message_at": r["last_message_at"],
                "message_count": r["message_count"],
                "first_message_id": r["first_message_id"],
                "pin_count": r["pin_count"],
            }
            for r in rows
        ]

    def messages_in(self, conversation_id: int, limit: int = 200, start: int | None = None) -> list[dict[str, Any]]:
        """The newest messages for the web page. With `start`, everything from that message on, with some
        earlier ones around it, so the page can go back to a message without a gap (PAGE_MAX at most)."""
        limit = max(1, min(int(limit), 1000))
        with self.db.lock:
            c = self.db.conn
            if start is not None:
                around = c.execute("SELECT MIN(id) FROM (SELECT id FROM messages WHERE conversation_id = ? AND id <= ? ORDER BY id DESC LIMIT ?)",
                                   (conversation_id, start, PAGE_BEFORE + 1)).fetchone()[0]
                rows = c.execute("SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? AND id >= ? ORDER BY id DESC LIMIT ?) ORDER BY id",
                                 (conversation_id, around or start, PAGE_MAX)).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM (SELECT * FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?) ORDER BY id",
                    (conversation_id, limit),
                ).fetchall()
            return self._for_page(c, conversation_id, self._decorate(c, [self._message_dict(r) for r in rows]))

    def pinned_in(self, conversation_id: int) -> list[dict[str, Any]]:
        """A channel's pinned messages, the latest pin first."""
        with self.db.lock:
            c = self.db.conn
            rows = c.execute("SELECT m.* FROM pins JOIN messages m ON m.id = pins.message_id WHERE pins.conversation_id = ? ORDER BY pins.at DESC",
                             (conversation_id,)).fetchall()
            return self._for_page(c, conversation_id, self._decorate(c, [self._message_dict(r) for r in rows]))

    def _for_page(self, c: Any, cid: int, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Adds what each message answers (`parent`, with `missing` if it was deleted), its direct replies and
        whether it is pinned."""
        if not msgs:
            return msgs
        first, last = min(m["id"] for m in msgs), max(m["id"] for m in msgs)
        pinned = {r["message_id"] for r in c.execute("SELECT message_id FROM pins WHERE conversation_id = ?", (cid,))}
        replies: dict[int, list[dict[str, Any]]] = {}
        for r in c.execute("SELECT id, sender_id, reply_to FROM messages WHERE conversation_id = ? AND reply_to BETWEEN ? AND ? ORDER BY id", (cid, first, last)):
            replies.setdefault(r["reply_to"], []).append({"id": r["id"], "sender_id": r["sender_id"]})
        wanted = sorted({m["reply_to"] for m in msgs if m["reply_to"]})
        parents: dict[int, dict[str, Any]] = {}
        for i in range(0, len(wanted), 500):
            some = wanted[i:i + 500]
            for r in c.execute(f"SELECT id, sender_id, body FROM messages WHERE conversation_id = ? AND id IN ({','.join('?' * len(some))})", (cid, *some)):
                parents[r["id"]] = {"id": r["id"], "sender_id": r["sender_id"], "excerpt": one_line(r["body"])[:PARENT_EXCERPT]}
        for m in msgs:
            m["pinned"] = m["id"] in pinned
            m["replies"] = replies.get(m["id"], [])
            m["parent"] = (parents.get(m["reply_to"]) or {"id": m["reply_to"], "missing": True}) if m["reply_to"] else None
        return msgs
