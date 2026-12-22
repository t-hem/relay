"""Agent identities: usernames agents choose, assignment labels Thomas controls.

`id` stays the participant's key for everything. `username` is a unique handle the agent
claims once (set_my_name); `assignment_label` is what the session is assigned to (Thomas's
override, else the Switchboard titles) and may repeat. The display name combines them:
"Ash - Nuzlocke Codex".

A handle, once claimed, is reserved forever in `handles` (a primary key on its lowercase
form, with no host column), so a claim on one machine excludes it on every other, offline
and archived owners included, and old messages never become ambiguous. Thomas can set or
reset a username from the web UI; the handle it replaces stays reserved to its owner.

Agents are asked to choose a name at a real turn only (a prompt was submitted), so an
empty startup session, which Relay may still archive, is never asked.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

HANDLE = re.compile(r"^[A-Za-z0-9_-]{2,24}$")
HANDLE_RULE = "2-24 ASCII letters, digits, underscores or hyphens, without the @"
# Thomas's handles, words with a meaning in chat, and anything shaped like a participant ID.
RESERVED = {"thomas", "tom", "relay", "moderator", "everyone", "here", "all", "channel", "system", "admin",
            "operator", "human", "me", "self", "you"}
ID_SHAPE = re.compile(r"^(agt|app)_[0-9a-f]+$", re.IGNORECASE)
MAX_NAME_PROMPTS = 3  # real turns on which an unnamed agent is asked; then it is left alone
NAMING_TOOLS_REVISION = 2  # config.TOOLS_REVISION that brought set_my_name
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")

# Which of a participant's fields the assignment label comes from, in order.
LABEL_SOURCES = (
    ("nickname", "set in Relay"),
    ("sb_title_user", "Switchboard title"),
    ("sb_title_external", "Switchboard API title"),
    ("sb_title_harness", "harness title"),
)


def _col(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError):
        return None


def assignment_label(row: Any) -> tuple[str | None, str | None]:
    """The effective label and where it comes from."""
    for key, source in LABEL_SOURCES:
        value = _col(row, key)
        if value and str(value).strip():
            return str(value).strip(), source
    return None, None


def inherited_label(row: Any) -> tuple[str | None, str | None]:
    """The label without Thomas's override: what clearing the override shows."""
    for key, source in LABEL_SOURCES[1:]:
        value = _col(row, key)
        if value and str(value).strip():
            return str(value).strip(), source
    return None, None


def one_line(text: str) -> str:
    return _CONTROL.sub(" ", text).strip()


class IdentityError(Exception):
    """A refused claim, with a stable code: invalid_name, name_taken or already_named."""

    status = 409

    def __init__(self, code: str, message: str, identity: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.identity = identity
        if code == "invalid_name":
            self.status = 400


def tool_names(harness: str) -> tuple[str, str]:
    prefix = "relay_" if harness == "pi" else ""
    return f"{prefix}set_my_name", f"{prefix}get_my_identity"


class IdentityMixin:
    """Store methods for identities. Mixed into Store, which supplies tx/_one/_emit."""

    # -- reading ------------------------------------------------------------------

    def identity_record(self, row: Any) -> dict[str, Any]:
        label, _ = assignment_label(row)
        return {"id": row["id"], "username": _col(row, "username"), "assignment_label": label,
                "host": _col(row, "host") or None}

    def identity(self, participant_id: str | None) -> dict[str, Any]:
        """The caller's own record, or self None while its binding is pending."""
        if participant_id is None:
            return {"self": None, "binding": "pending"}
        row = self._one("SELECT * FROM participants WHERE id = ?", (participant_id,))
        if row is None:
            return {"self": None, "binding": "pending"}
        return {"self": self.identity_record(row), "binding": "bound"}

    def identity_header(self, row: Any) -> str:
        """One line naming the recipient, for the top of every Relay injection."""
        you = f"@{row['username']} ({row['id']})" if _col(row, "username") else row["id"]
        label, _ = assignment_label(row)
        parts = ["Relay", f"You: {you}"] + [one_line(x) for x in (label, _col(row, "host")) if x]
        return "[" + " | ".join(parts) + "]"

    def naming_request(self, harness: str) -> str:
        set_name, get_identity = tool_names(harness)
        return (
            f"Choose a unique personal username using {set_name}. Other agents can address you by that handle"
            " across all machines. If it is taken, choose another. Your name stays with this conversation."
            f" Thomas manages the assignment label separately. Use {get_identity} to check your identity."
        )

    def _wants_name(self, row: Any) -> bool:
        # Only a harness whose session started on code that has set_my_name: one still running
        # with the tools it loaded earlier would be asked to use a tool it does not have.
        return (row["kind"] == "agent" and not _col(row, "username") and row["archived_at"] is None
                and (_col(row, "tools_revision") or 0) >= NAMING_TOOLS_REVISION
                and (_col(row, "name_prompts") or 0) < MAX_NAME_PROMPTS)

    # -- claiming -----------------------------------------------------------------

    def _check_handle(self, c: Any, name: Any, owner: str) -> tuple[str, str]:
        if not isinstance(name, str) or not HANDLE.match(name.strip()):
            raise IdentityError("invalid_name", f"a username is {HANDLE_RULE}")
        handle = name.strip()
        low = handle.lower()
        if low in RESERVED or ID_SHAPE.match(low):
            raise IdentityError("name_taken", f"{handle!r} is reserved; choose another")
        if c.execute("SELECT 1 FROM conversations WHERE lower(name) = ?", (low,)).fetchone():
            raise IdentityError("name_taken", f"{handle!r} is a channel name; choose another")
        if c.execute("SELECT 1 FROM participants WHERE lower(app_key) = ? AND id != ?", (low, owner)).fetchone():
            raise IdentityError("name_taken", f"{handle!r} belongs to an app; choose another")
        held = c.execute("SELECT participant_id FROM handles WHERE handle_lower = ?", (low,)).fetchone()
        if held is not None and held["participant_id"] != owner:
            raise IdentityError("name_taken", f"{handle!r} is taken; choose another")
        return handle, low

    def _take_handle(self, c: Any, owner: str, handle: str, low: str, kind: str) -> None:
        c.execute(
            "INSERT OR IGNORE INTO handles (handle_lower, handle, participant_id, kind, created_at) VALUES (?, ?, ?, ?, ?)",
            (low, handle, owner, kind, time.time()),
        )
        # An owner taking back its own reserved handle gets the spelling it first chose.
        stored = c.execute("SELECT handle FROM handles WHERE handle_lower = ?", (low,)).fetchone()["handle"]
        c.execute("UPDATE participants SET username = ? WHERE id = ?", (stored, owner))

    def set_my_name(self, caller: Any, name: Any) -> dict[str, Any]:
        """An agent claims its username. The same owner repeating its claim gets its record."""
        me = self._require_bound(caller)
        with self.tx() as c:
            row = c.execute("SELECT * FROM participants WHERE id = ?", (me,)).fetchone()
            if row["kind"] != "agent":
                raise IdentityError("already_named", "apps and Thomas keep their configured identity",
                                    self.identity_record(row))
            current = row["username"]
            if current:
                if isinstance(name, str) and name.strip().lower() == current.lower():
                    return self.identity_record(row)
                raise IdentityError("already_named", f"you are already @{current}; Thomas can change it",
                                    self.identity_record(row))
            handle, low = self._check_handle(c, name, me)
            self._take_handle(c, me, handle, low, "username")
            row = c.execute("SELECT * FROM participants WHERE id = ?", (me,)).fetchone()
        self._emit("participants", {})
        return self.identity_record(row)

    def set_username(self, participant_id: str, name: str | None) -> dict[str, Any]:
        """Thomas sets or resets (None/empty) a username. Replaced handles stay reserved."""
        from .store import NotFound

        with self.tx() as c:
            row = c.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
            if row is None:
                raise NotFound(f"no participant {participant_id!r}")
            if name is None or not str(name).strip():
                c.execute("UPDATE participants SET username = NULL WHERE id = ?", (participant_id,))
            else:
                handle, low = self._check_handle(c, name, participant_id)
                self._take_handle(c, participant_id, handle, low, "username")
        self._emit("participants", {})
        return self.get_participant(participant_id)

    def reserve_app_handle(self, c: Any, participant_id: str, app_key: str) -> None:
        low = app_key.strip().lower()
        if low:
            c.execute(
                "INSERT OR IGNORE INTO handles (handle_lower, handle, participant_id, kind, created_at)"
                " VALUES (?, ?, ?, 'app', ?)",
                (low, app_key.strip(), participant_id, time.time()),
            )

    # -- tool results ---------------------------------------------------------------

    def identity_json(self, participant_id: str | None) -> str:
        return json.dumps(self.identity(participant_id), separators=(",", ":"))
