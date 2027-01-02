"""SQLite schema and connection.

Plain sqlite3 behind a lock: one user and a few dozen agents never need more,
and keeping SQL portable leaves a later move to Postgres open.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS participants (
    id            TEXT PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('agent', 'app', 'human')),
    lifetime      TEXT NOT NULL CHECK (lifetime IN ('temporary', 'permanent')),
    description   TEXT NOT NULL DEFAULT '',
    model         TEXT NOT NULL DEFAULT '',
    harness       TEXT NOT NULL DEFAULT '',
    host          TEXT NOT NULL DEFAULT '',
    app_key       TEXT UNIQUE,          -- stable ID an app registers under
    app_token     TEXT UNIQUE,          -- SHA-256 of an external agent's token
    last_seen     REAL,                 -- NULL = offline
    archived_at   REAL,
    created_at    REAL NOT NULL
);

-- One harness conversation maps to one participant (resume keeps it, fork makes a new one).
CREATE TABLE IF NOT EXISTS harness_sessions (
    harness            TEXT NOT NULL,
    session_id         TEXT NOT NULL,
    participant_id     TEXT NOT NULL REFERENCES participants(id),
    parent_session_id  TEXT,
    cwd                TEXT NOT NULL DEFAULT '',
    created_at         REAL NOT NULL,
    PRIMARY KEY (harness, session_id)
);

-- A running MCP shim (one per harness process). Its token authenticates tool calls.
CREATE TABLE IF NOT EXISTS shims (
    token           TEXT PRIMARY KEY,
    harness         TEXT NOT NULL,
    host            TEXT NOT NULL,
    ancestors       TEXT NOT NULL,      -- JSON list of PIDs, nearest first
    participant_id  TEXT REFERENCES participants(id),
    last_seen       REAL NOT NULL,
    created_at      REAL NOT NULL
);

-- A session-start hook that arrived before its shim registered.
CREATE TABLE IF NOT EXISTS pending_bindings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    harness         TEXT NOT NULL,
    host            TEXT NOT NULL,
    ancestors       TEXT NOT NULL,
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    created_at      REAL NOT NULL
);

-- Keep active (retired: Switchboard keeps sessions running). Unused; kept so old databases open.
CREATE TABLE IF NOT EXISTS keep_active (
    participant_id   TEXT PRIMARY KEY REFERENCES participants(id),
    enabled          INTEGER NOT NULL DEFAULT 1,
    host             TEXT NOT NULL,
    sb_agent         TEXT NOT NULL,     -- Switchboard agent name; resolves the account on the host
    harness          TEXT NOT NULL,     -- as Switchboard names it: claude, codex, vibe, pi
    conversation_id  TEXT NOT NULL,
    cwd              TEXT NOT NULL,
    label            TEXT NOT NULL DEFAULT '',
    state            TEXT NOT NULL DEFAULT 'pending',
    detail           TEXT,
    attempts         INTEGER NOT NULL DEFAULT 0,
    next_attempt_at  REAL NOT NULL DEFAULT 0,
    restore_id       TEXT,              -- the request handed to the host, awaiting its terminal
    restore_sent_at  REAL,
    sb_session_id    TEXT,
    running_since    REAL,
    updated_at       REAL NOT NULL
);

-- The operator's settings from the web UI's settings page (JSON values), read on every use, so a
-- change applies at once without a restart.
-- A channel's own settings (channels.py): participant lists and numbers, as JSON.
CREATE TABLE IF NOT EXISTS channel_settings (
    conversation_id  INTEGER NOT NULL REFERENCES conversations(id),
    key              TEXT NOT NULL,
    value            TEXT NOT NULL,
    PRIMARY KEY (conversation_id, key)
);

CREATE TABLE IF NOT EXISTS settings (
    key     TEXT PRIMARY KEY,
    value   TEXT NOT NULL
);

-- Requests to Relay, Relay's own requests (to Switchboard) and each immediate wake handed
-- out, for the web UI's "Requests & responses" page. Pruned by age (see reqlog.py).
CREATE TABLE IF NOT EXISTS request_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    at          REAL NOT NULL,
    direction   TEXT NOT NULL,      -- in | out | wake
    method      TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL,
    status      INTEGER,
    duration_ms REAL,
    caller      TEXT,               -- participant ID, when known
    peer        TEXT,               -- client address, the host called, or the woken agent
    polling     INTEGER NOT NULL DEFAULT 0,  -- heartbeats, long-polls, inventories: hidden by default
    request     TEXT,
    response    TEXT
);
CREATE INDEX IF NOT EXISTS request_log_at ON request_log (at);

-- Every handle ever claimed (usernames, app keys), reserved forever to its owner. The
-- primary key on the lowercase form, with no host column, makes claims exclusive across
-- every machine (see identity.py).
CREATE TABLE IF NOT EXISTS handles (
    handle_lower    TEXT PRIMARY KEY,
    handle          TEXT NOT NULL,
    participant_id  TEXT REFERENCES participants(id),
    kind            TEXT NOT NULL,      -- username | app
    created_at      REAL NOT NULL
);

-- When each host's Switchboard inventory last arrived: a host not reporting is offline.
CREATE TABLE IF NOT EXISTS switchboard_hosts (
    host               TEXT PRIMARY KEY,
    last_inventory_at  REAL NOT NULL,
    last_launch_at     REAL
);

CREATE TABLE IF NOT EXISTS conversations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL CHECK (kind IN ('dm', 'channel')),
    name        TEXT UNIQUE,            -- channels only, e.g. 'general'
    dm_key      TEXT UNIQUE,            -- DMs only: sorted 'a|b'
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS conversation_members (
    conversation_id  INTEGER NOT NULL REFERENCES conversations(id),
    participant_id   TEXT NOT NULL REFERENCES participants(id),
    PRIMARY KEY (conversation_id, participant_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id     INTEGER NOT NULL REFERENCES conversations(id),
    sender_id           TEXT NOT NULL REFERENCES participants(id),
    body                TEXT NOT NULL,
    requested_delivery  TEXT NOT NULL,
    granted_delivery    TEXT NOT NULL,
    downgrade_reason    TEXT,
    chain_id            TEXT,
    created_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_conversation ON messages (conversation_id, id);

-- A channel post that @mentions a participant. read_at is set when the mention is returned to it.
CREATE TABLE IF NOT EXISTS mentions (
    message_id          INTEGER NOT NULL REFERENCES messages(id),
    participant_id      TEXT NOT NULL REFERENCES participants(id),
    granted_delivery    TEXT NOT NULL,
    downgrade_reason    TEXT,
    read_at             REAL,
    PRIMARY KEY (message_id, participant_id)
);
CREATE INDEX IF NOT EXISTS mentions_unread ON mentions (participant_id, read_at);

-- An immediate DM or mention waiting for the recipient's wake transport to take it.
CREATE TABLE IF NOT EXISTS wakes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    message_id      INTEGER REFERENCES messages(id),  -- none for 'attention'
    sender_id       TEXT NOT NULL REFERENCES participants(id),
    -- ack: tells the author it was seen. attention: tells an agent that the operator dismissed its request
    kind            TEXT NOT NULL CHECK (kind IN ('dm', 'mention', 'ack', 'attention')),
    state           TEXT NOT NULL DEFAULT 'pending',  -- pending, sent, dropped
    created_at      REAL NOT NULL,
    sent_at         REAL
);
CREATE INDEX IF NOT EXISTS wakes_pending ON wakes (participant_id, state);

-- Roles and permissions (permissions.py).
CREATE TABLE IF NOT EXISTS roles (
    id           TEXT PRIMARY KEY,
    description  TEXT NOT NULL DEFAULT '',
    builtin      INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS role_grants (
    role_id     TEXT NOT NULL REFERENCES roles(id),
    permission  TEXT NOT NULL,
    PRIMARY KEY (role_id, permission)
);
CREATE TABLE IF NOT EXISTS participant_roles (
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    role_id         TEXT NOT NULL REFERENCES roles(id),
    PRIMARY KEY (participant_id, role_id)
);
CREATE TABLE IF NOT EXISTS channel_overrides (
    conversation_id  INTEGER NOT NULL REFERENCES conversations(id),
    subject_kind     TEXT NOT NULL CHECK (subject_kind IN ('role', 'participant')),
    subject_id       TEXT NOT NULL,
    permission       TEXT NOT NULL,
    effect           TEXT NOT NULL CHECK (effect IN ('allow', 'deny')),
    PRIMARY KEY (conversation_id, subject_kind, subject_id, permission)
);
-- Who stands for an application (contacts.py). No foreign key: a contact that was deleted is shown as such.
CREATE TABLE IF NOT EXISTS application_contacts (
    application_key  TEXT PRIMARY KEY,   -- casefolded name
    application      TEXT NOT NULL,
    participant_id   TEXT NOT NULL,
    set_at           REAL NOT NULL
);
-- Mention groups (mentions.py): a name reserved in handles, members, no authority.
CREATE TABLE IF NOT EXISTS mention_groups (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL UNIQUE,
    description  TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mention_group_members (
    group_id        INTEGER NOT NULL REFERENCES mention_groups(id),
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    PRIMARY KEY (group_id, participant_id)
);
-- Acknowledgements (acks.py): the latest status each participant gave a message.
CREATE TABLE IF NOT EXISTS message_acks (
    message_id      INTEGER NOT NULL REFERENCES messages(id),
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    note            TEXT NOT NULL DEFAULT '',
    at              REAL NOT NULL,
    PRIMARY KEY (message_id, participant_id)
);
-- Every status an acknowledgement has had, the current one included.
CREATE TABLE IF NOT EXISTS ack_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      INTEGER NOT NULL REFERENCES messages(id),
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    status          TEXT NOT NULL,
    request_id      TEXT,               -- given by a caller that may retry
    at              REAL NOT NULL,
    UNIQUE (message_id, participant_id, request_id)
);
-- Requests for the operator's attention (attention.py). `closed_by`: agent, replaced or dismissed. `told_at`: when
-- the agent was shown that they dismissed it.
CREATE TABLE IF NOT EXISTS attention_requests (
    id              TEXT PRIMARY KEY,
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    reason          TEXT NOT NULL,
    created_at      REAL NOT NULL,
    closed_at       REAL,
    closed_by       TEXT,
    told_at         REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS attention_open ON attention_requests (participant_id) WHERE closed_at IS NULL;
-- The last time an agent was reminded of request_attention after ending a turn on a question: a hash of it, never its text.
CREATE TABLE IF NOT EXISTS attention_reminders (
    participant_id  TEXT PRIMARY KEY REFERENCES participants(id),
    question        TEXT NOT NULL,
    reminded_at     REAL NOT NULL
);
-- The activity board (tasks.py). Not Switchboard's tasks.
CREATE TABLE IF NOT EXISTS tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    application  TEXT NOT NULL DEFAULT '',
    scope        TEXT NOT NULL DEFAULT '',
    owner_id     TEXT NOT NULL REFERENCES participants(id),
    lead_id      TEXT REFERENCES participants(id),
    action       TEXT NOT NULL,
    resources    TEXT NOT NULL DEFAULT '[]',   -- JSON list of strings
    state        TEXT NOT NULL CHECK (state IN ('active', 'waiting', 'blocked', 'done', 'abandoned')),
    blocker      TEXT NOT NULL DEFAULT '',     -- or the closing note once finished
    refs         TEXT NOT NULL DEFAULT '[]',   -- JSON list: message IDs, commits, paths, URLs
    private      INTEGER NOT NULL DEFAULT 0,
    revision     INTEGER NOT NULL DEFAULT 1,
    created_by   TEXT,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    finished_at  REAL
);
CREATE TABLE IF NOT EXISTS task_collaborators (
    task_id         INTEGER NOT NULL REFERENCES tasks(id),
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    PRIMARY KEY (task_id, participant_id)
);
-- Pinned channel messages (context.py).
CREATE TABLE IF NOT EXISTS pins (
    conversation_id  INTEGER NOT NULL REFERENCES conversations(id),
    message_id       INTEGER NOT NULL PRIMARY KEY REFERENCES messages(id),
    pinned_by        TEXT,
    at               REAL NOT NULL
);
-- Files (files.py). `message_id` is empty until it is sent; `gone_at` is when its bytes were deleted.
CREATE TABLE IF NOT EXISTS files (
    id           TEXT PRIMARY KEY,
    uploader_id  TEXT NOT NULL REFERENCES participants(id),
    message_id   INTEGER REFERENCES messages(id),
    position     INTEGER NOT NULL DEFAULT 0,
    name         TEXT NOT NULL,
    size         INTEGER NOT NULL,
    media_type   TEXT NOT NULL,
    is_text      INTEGER NOT NULL,
    sha256       TEXT NOT NULL,
    uploaded_at  REAL NOT NULL,
    expires_at   REAL NOT NULL,
    gone_at      REAL
);
CREATE INDEX IF NOT EXISTS files_message ON files(message_id);
-- Teams (teams.py). A database from before 2026-12-26 also has execution_profiles, no longer used.
CREATE TABLE IF NOT EXISTS team_members (
    member_id          TEXT PRIMARY KEY REFERENCES participants(id),
    lead_id            TEXT NOT NULL REFERENCES participants(id),
    profile            TEXT,
    application        TEXT NOT NULL DEFAULT '',
    responsibilities   TEXT NOT NULL DEFAULT '',
    state              TEXT NOT NULL DEFAULT 'active',  -- active, stopping, stopped
    stop_session_id    TEXT,
    stop_requested_at  REAL,
    retired_at         REAL,
    created_at         REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS team_launches (
    id               TEXT PRIMARY KEY,
    lead_id          TEXT NOT NULL REFERENCES participants(id),
    request_key      TEXT NOT NULL,
    mode             TEXT NOT NULL,
    member_id        TEXT,
    profile          TEXT,
    host             TEXT,
    agent            TEXT,
    cwd              TEXT,
    conversation_id  TEXT,             -- resume this conversation; NULL for a new hire
    application      TEXT NOT NULL DEFAULT '',
    brief            TEXT NOT NULL DEFAULT '',
    state            TEXT NOT NULL,    -- pending, launching, started, failed
    sb_session_id    TEXT,
    detail           TEXT,
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    UNIQUE (lead_id, request_key)
);
-- Sensitive changes and refused broad wakes.
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      REAL NOT NULL,
    actor   TEXT,
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT '{}'
);

-- A wake sent to an external agent (external.py), until its program confirms it.
CREATE TABLE IF NOT EXISTS external_wakes (
    id              TEXT PRIMARY KEY,
    participant_id  TEXT NOT NULL REFERENCES participants(id),
    wake_ids        TEXT NOT NULL,      -- JSON lists
    message_ids     TEXT NOT NULL,
    text            TEXT NOT NULL,
    created_at      REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS read_state (
    participant_id        TEXT NOT NULL REFERENCES participants(id),
    conversation_id       INTEGER NOT NULL REFERENCES conversations(id),
    last_read_message_id  INTEGER NOT NULL,
    PRIMARY KEY (participant_id, conversation_id)
);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = None if str(path) == ":memory:" else Path(path)
        if self.path is not None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.lock = threading.RLock()

    # Columns added after the first release, by table. New columns go here, not only in
    # SCHEMA, so existing databases pick them up.
    ADDED_COLUMNS = {
        "messages": {
            "reply_to": "INTEGER",  # the message this one answers, in the same conversation
        },
        "wakes": {
            # How a handed-out wake travelled (step 6): the listener hook, or a Harness Bridge
            # delivery with its ID and receipt state (queued, delivered, failed, uncertain).
            "transport": "TEXT",
            "delivery_id": "TEXT",
            "transport_state": "TEXT",
            "transport_detail": "TEXT",
            "transport_at": "REAL",  # when transport_state was last reported
            "turn_started_at": "REAL",  # the harness said this delivery started a turn
            "sender_told": "INTEGER NOT NULL DEFAULT 0",  # its failure has been shown to the sender
        },
        "conversations": {
            "topic": "TEXT NOT NULL DEFAULT ''",   # channels only
            "archived_at": "REAL",                  # an archived channel keeps its history, takes no posts
            "created_by": "TEXT",
        },
        "participants": {
            "nickname": "TEXT",                 # unused: the old assignment label
            # Profile (step 4). NULL = never set, so the one-time label migration can tell.
            "application": "TEXT",              # the project, e.g. Atlas; set by the operator (or the team's lead)
            "responsibilities": "TEXT",         # current scope, e.g. "Search routing and ranking"
            "responsibilities_source": "TEXT",  # label (migrated verbatim), operator, lead
            "username": "TEXT",                 # the handle the agent claimed (identity.py)
            "name_prompts": "INTEGER NOT NULL DEFAULT 0",  # real turns it was asked to choose one
            "tools_revision": "INTEGER NOT NULL DEFAULT 0",  # what its session start reported (config.TOOLS_REVISION)
            # Current activity (activity.py): when `description` was set, when to ask about it next
            # (NULL: not at all), and the agent's last turn start or end.
            "activity_set_at": "REAL",
            "activity_remind_at": "REAL",
            "active_at": "REAL",
            "harness_profile": "TEXT NOT NULL DEFAULT ''",  # e.g. which Claude account
            "sb_session_id": "TEXT",            # Switchboard session, when launched by it
            "sb_agent": "TEXT",
            # Folder Switchboard launched the terminal in: where the harness files the
            # conversation, unlike a hook's cwd, which follows the shell.
            "sb_cwd": "TEXT",
            # The folder it works in now, as relay-bridge sees it (the harness process's own).
            "directory": "TEXT NOT NULL DEFAULT ''",
            # Where a lead's new teammates start, if not in its own folder (teams.py). Set by the operator.
            "team_folder": "TEXT NOT NULL DEFAULT ''",
            "sb_title_user": "TEXT",            # unused, like the two below: labels came from these
            "sb_title_external": "TEXT",
            "sb_title_harness": "TEXT",
            # Extra modes the harness plugin can deliver, e.g. "immediate"; normal always works.
            "delivery_modes": "TEXT NOT NULL DEFAULT ''",
            # Highest unread message already mentioned in an unread notice.
            "notified_message_id": "INTEGER NOT NULL DEFAULT 0",
            # Process chain of the latest session-start hook, nearest first (JSON), to find
            # the Switchboard session running it.
            "hook_ancestors": "TEXT",
            # When the session's wake transport (relay-bridge, or an external agent's connection) last asked for wakes.
            "wake_listener_at": "REAL",
            # Why its harness can't take wakes although it is linked (relay-bridge), or empty.
            "wake_problem": "TEXT NOT NULL DEFAULT ''",
            # Set when a wake is handed out, cleared when the listener asks again: the
            # agent is taking the woken turn, and later wakes queue until it is done.
            "wake_outstanding": "INTEGER NOT NULL DEFAULT 0",
            # Set while the agent is taking a turn (a prompt was submitted, or a wake handed
            # out), cleared when its harness reports the turn ended. Wakes wait meanwhile.
            "turn_busy_at": "REAL",
            # Set once its harness reports a turn ending, so Relay knows it will hear the
            # end and can hold wakes; harnesses that never report keep the old behaviour.
            "turn_events": "INTEGER NOT NULL DEFAULT 0",
        },
        "roles": {
            "position": "INTEGER NOT NULL DEFAULT 0",  # the operator's order, the first counts most (permissions.ROLE_ORDER)
        },
        "role_grants": {
            "effect": "TEXT NOT NULL DEFAULT 'allow'",  # allow or deny; no row: inherit
        },
        "mention_groups": {
            "color": "TEXT NOT NULL DEFAULT ''",       # of its members' names in the web page, "#rrggbb" or none
            "position": "INTEGER NOT NULL DEFAULT 0",  # the operator's order, the first on top; equal ones by name
        },
        "message_acks": {
            # When the message's author was shown this acknowledgement. NULL: still to be told.
            "told_at": "REAL",
            "status": "TEXT NOT NULL DEFAULT 'ack'",  # acks.STATUSES; the older ones only said "seen"
        },
        "shims": {
            "harness_pid": "INTEGER",           # the harness process this shim serves
            "bridge_problem": "TEXT NOT NULL DEFAULT ''",  # why its Harness Bridge binding couldn't say whose it is
        },
        "mentions": {
            # Why the post reached this participant: mention (an @name), always_receive (it
            # gets every #general post as immediate) or always_send (the sender's posts go
            # to every online agent as immediate). Set in the settings page.
            "reason": "TEXT NOT NULL DEFAULT 'mention'",
        },
        "harness_sessions": {
            "ended_at": "REAL",                 # set by session_end, cleared by session_start
        },
        "pending_bindings": {
            # Kept for the whole session, so shims that start later join it (see MULTI_SHIM_HARNESSES).
            "sticky": "INTEGER NOT NULL DEFAULT 0",
        },
    }

    def _migrate(self) -> None:
        for table, columns in self.ADDED_COLUMNS.items():
            have = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns.items():
                if name not in have:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                    if (table, name) == ("message_acks", "told_at"):
                        # From before acknowledgements told anyone: old news, not to be announced now.
                        self.conn.execute("UPDATE message_acks SET told_at = at")
                    if (table, name) == ("participants", "directory"):  # until a live session reports it
                        self.conn.execute("UPDATE participants SET directory = COALESCE(NULLIF(sb_cwd, ''), (SELECT h.cwd FROM harness_sessions h"
                                          " WHERE h.participant_id = participants.id ORDER BY h.created_at DESC LIMIT 1), '')")
        self.conn.execute("INSERT INTO ack_history (message_id, participant_id, status, at) SELECT message_id, participant_id, status, at"
                          " FROM message_acks a WHERE NOT EXISTS (SELECT 1 FROM ack_history h WHERE h.message_id = a.message_id"
                          " AND h.participant_id = a.participant_id)")
        self._update_wakes_table()
        # Delivery used to be passive/active/immediate; both of the first two are now "normal".
        for col in ("requested_delivery", "granted_delivery"):
            self.conn.execute(f"UPDATE messages SET {col} = 'normal' WHERE {col} IN ('passive', 'active')")
        self.conn.execute("UPDATE participants SET delivery_modes = '' WHERE delivery_modes = 'active'")
        # Every DM wakes now; the permission that allowed asking for it is gone.
        for table in ("role_grants", "channel_overrides"):
            if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                self.conn.execute(f"DELETE FROM {table} WHERE permission = 'dm.immediate'")

    def _update_wakes_table(self) -> None:
        """`wakes.kind` got more values, and one of them has no message. SQLite can't change that in place, so the table is copied once."""
        sql = self.conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'wakes'").fetchone()["sql"]
        if "'attention')" in sql:
            return
        new = re.sub(r"kind IN \('dm', 'mention'(, 'ack')?\)", "kind IN ('dm', 'mention', 'ack', 'attention')", sql)
        new = re.sub(r"(message_id\s+INTEGER) NOT NULL", r"\1", new)
        if "'attention')" not in new or not re.search(r"message_id\s+INTEGER REFERENCES", new):
            raise RuntimeError("the wakes table isn't in a form this version of Relay knows")
        cols = ", ".join(r["name"] for r in self.conn.execute("PRAGMA table_info(wakes)"))
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("ALTER TABLE wakes RENAME TO wakes_before")
            self.conn.execute(new)
            self.conn.execute(f"INSERT INTO wakes ({cols}) SELECT {cols} FROM wakes_before")
            self.conn.execute("DROP TABLE wakes_before")
            self.conn.execute("CREATE INDEX IF NOT EXISTS wakes_pending ON wakes (participant_id, state)")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def close(self) -> None:
        self.conn.close()
