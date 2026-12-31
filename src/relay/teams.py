"""Teams: a lead's durable roster of teammates, and starting, resuming and stopping them.

The roster lives here, apart from any session: a teammate stays on it while stopped, offline or
on another host. A running teammate is an ordinary interactive session started through the host's
Switchboard (the execution connector): Relay queues the launch or stop, the host's sync loop
carries it out with the local daemon's own token, and reports back. No model ever sees that
token, and nothing here creates Switchboard tasks, changes persistence (Switchboard's), restarts a
teammate on its own, or starts one because a message arrived.

A lead hires any of the harnesses on the operator's list (Switchboard agents), always on its own machine and in
its own folder, or the folder the operator set for it. The harness picks the model. A roster holds three teammates unless the operator changes that, stopped ones and hires still under way included. A lead
manages only its own team (team.spawn / team.resume / team.stop plus ownership), teammates can't
run teams of their own, and finishing a task never stops anyone.
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

from .config import HUMAN_ID, OPERATOR
from .identity import one_line

MODES = ("auto", "existing", "random", "new")
SB_HARNESS = {"claude-code": "claude", "codex": "codex", "vibe": "vibe", "pi": "pi"}  # Relay → Switchboard names
LAUNCH_STALE = 300  # a launch whose host shows no session for it after this long is reported failed
PENDING_STALE = 3600  # one its host never picked up; nothing was started, and it shouldn't be days later
ASSIGN_HOLD = 600   # someone just given work isn't picked again for this long, unless it finishes a task before
TEAM_SIZE = (3, 1, 20)  # default, lowest, highest
TEAM_HARNESSES = ("claude", "claude 2", "codex", "pi", "vibe")  # until the operator changes the list
BRIEF_WAIT = 60     # a new teammate's brief waits this long for its wake listener, then goes to its inbox


def _harness_key(name: str) -> str:
    """"Claude-2" is "claude 2"; "claude-1" and Relay's own "claude-code" are "claude"."""
    key = " ".join(name.lower().replace("-", " ").replace("_", " ").split())
    return "claude" if key == "claude code" else key.removesuffix(" 1")


class TeamsMixin:
    """Mixed into Store."""

    def _resume_target(self, c: Any, p: Any) -> dict[str, str]:
        """How to bring an agent back: its latest conversation, in the Switchboard agent and
        folder it last ran in. Only agents seen in a Switchboard terminal qualify."""
        from .store import RelayError

        if p is None or p["kind"] != "agent":
            raise RelayError("only agents can be resumed")
        harness = SB_HARNESS.get(p["harness"])
        if harness is None:
            raise RelayError(f"{p['harness'] or 'this harness'} agents cannot be resumed")
        hs = c.execute("SELECT session_id, cwd FROM harness_sessions WHERE participant_id = ? ORDER BY created_at DESC LIMIT 1",
                       (p["id"],)).fetchone()
        if not p["sb_agent"] or hs is None or not p["host"]:
            raise RelayError("only agents seen in a Switchboard terminal can be resumed")
        # The terminal's launch folder first: the harness files the conversation under it.
        cwd = p["sb_cwd"] or hs["cwd"]
        if not cwd:
            raise RelayError("the agent's folder is not known")
        return {"host": p["host"], "agent": p["sb_agent"], "harness": harness, "conv": hs["session_id"], "cwd": cwd}

    # -- what a lead can hire -------------------------------------------------------------------

    def _team_harnesses(self, c: Any) -> list[str]:
        """The Switchboard agents any lead can hire, by their Switchboard names."""
        row = c.execute("SELECT value FROM settings WHERE key = 'team_harnesses'").fetchone()
        return json.loads(row["value"]) if row is not None else list(TEAM_HARNESSES)

    def set_team_harnesses(self, names: Any) -> list[str]:
        from .store import RelayError

        names = list({_harness_key(n): n for n in (one_line(str(n))[:40] for n in names or []) if n}.values())
        if not 1 <= len(names) <= 20:
            raise RelayError("name 1 to 20 harnesses")
        with self.tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES ('team_harnesses', ?) ON CONFLICT DO UPDATE SET value = excluded.value", (json.dumps(names),))
            self._audit(c, HUMAN_ID, "team.harnesses", {"after": names})
        self._emit("participants", {})
        return names

    def _pick_harness(self, c: Any, lead: str, name: str | None) -> str:
        """The one named, else the kind the lead itself runs in, else the first."""
        from .store import RelayError

        offered = {_harness_key(n): n for n in self._team_harnesses(c)}
        if name and name.strip():
            if (found := offered.get(_harness_key(name))) is None:
                raise RelayError(f"you can't hire {one_line(name)[:40]!r}; choose from: {', '.join(offered.values())}")
            return found
        p = c.execute("SELECT * FROM participants WHERE id = ?", (lead,)).fetchone()
        return offered.get(_harness_key(p["sb_agent"] or p["harness"] or "")) or next(iter(offered.values()))

    def _lead_home(self, c: Any, lead: str) -> dict[str, Any]:
        """Where a lead's new teammates start: its own machine, and the folder the operator set or else its own.
        `folder` is None when neither is known."""
        p = c.execute("SELECT * FROM participants WHERE id = ?", (lead,)).fetchone()
        hs = c.execute("SELECT cwd FROM harness_sessions WHERE participant_id = ? ORDER BY created_at DESC LIMIT 1", (lead,)).fetchone()
        # Its terminal's folder first: a session's own can move while it works.
        own = p["sb_cwd"] or (hs["cwd"] if hs is not None else None) or None
        return {"host": p["host"] or None, "folder": p["team_folder"] or own, "own_folder": own, "set_folder": p["team_folder"] or None}

    def set_team_folder(self, lead: str, folder: str) -> dict[str, Any]:
        """The operator's choice of folder for a lead's new teammates; empty goes back to the lead's own."""
        from .store import NotFound, RelayError

        folder = one_line(folder or "")
        if folder and not folder.startswith("/"):
            raise RelayError("the folder is a full path, starting with /")
        with self.tx() as c:
            if c.execute("SELECT 1 FROM participants WHERE id = ? AND kind = 'agent'", (lead,)).fetchone() is None:
                raise NotFound(f"no agent {lead!r}")
            c.execute("UPDATE participants SET team_folder = ? WHERE id = ?", (folder, lead))
            self._audit(c, HUMAN_ID, "team.folder", {"lead": lead, "folder": folder})
            home = self._lead_home(c, lead)
        self._emit("participants", {})
        return home

    def _leads(self, c: Any) -> list[str]:
        """Agents that can run a team: allowed to hire and on nobody else's."""
        return [r["id"] for r in c.execute("SELECT id FROM participants WHERE kind = 'agent' AND archived_at IS NULL ORDER BY created_at").fetchall()
                if self._allowed(c, r["id"], "team.spawn")]

    # -- roster ---------------------------------------------------------------------------------

    def _team_size(self, c: Any) -> int:
        row = c.execute("SELECT value FROM settings WHERE key = 'team_size'").fetchone()
        return json.loads(row["value"]) if row is not None else TEAM_SIZE[0]

    def set_team_size(self, value: Any) -> int:
        """How many teammates a lead's roster may hold. Bigger rosters stay as they are and only stop growing."""
        from .store import RelayError

        if not isinstance(value, int) or isinstance(value, bool) or not TEAM_SIZE[1] <= value <= TEAM_SIZE[2]:
            raise RelayError(f"a roster holds {TEAM_SIZE[1]} to {TEAM_SIZE[2]} teammates")
        with self.tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES ('team_size', ?) ON CONFLICT DO UPDATE SET value = excluded.value", (json.dumps(value),))
        self._emit("participants", {})
        return value

    def _roster_used(self, c: Any, lead: str) -> int:
        """Places taken: everyone not retired, and hires that haven't joined yet."""
        return (c.execute("SELECT COUNT(*) FROM team_members WHERE lead_id = ? AND retired_at IS NULL", (lead,)).fetchone()[0]
                + c.execute("SELECT COUNT(*) FROM team_launches WHERE lead_id = ? AND member_id IS NULL AND state IN ('pending', 'launching')",
                            (lead,)).fetchone()[0])

    def roster_of(self, viewer: str, application: str | None = None, availability: str | None = None) -> dict[str, Any]:
        """A lead's teammates, how full its roster is and what it can hire. A teammate sees its team only."""
        members = self.list_teammates(viewer, application, availability)
        with self.tx() as c:
            self._expire_launches(c)
            hires = not self._is_teammate(c, viewer) and self._allowed(c, viewer, "team.spawn")
            return {"members": members, "used": self._roster_used(c, viewer) if hires else None, "limit": self._team_size(c) if hires else None,
                    "hire": {**{k: v for k, v in self._lead_home(c, viewer).items() if k in ("host", "folder")},
                             "harnesses": self._team_harnesses(c), "default": self._pick_harness(c, viewer, None)} if hires else None}

    def rosters(self) -> dict[str, Any]:
        """For the web page: how full each roster is, the leads and where their teammates start, and what they can hire."""
        with self.tx() as c:
            self._expire_launches(c)
            leads = [r["lead_id"] for r in c.execute("SELECT lead_id FROM team_members WHERE retired_at IS NULL UNION SELECT lead_id FROM team_launches"
                                                     " WHERE member_id IS NULL AND state IN ('pending', 'launching')")]
            return {"limit": self._team_size(c), "used": {lead: self._roster_used(c, lead) for lead in leads},
                    "harnesses": self._team_harnesses(c), "leads": [{"id": lead, **self._lead_home(c, lead)} for lead in self._leads(c)]}

    def _expire_launches(self, c: Any) -> None:
        c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE state = 'pending' AND created_at < ?",
                  ("its host didn't pick it up within an hour, so nothing was started", time.time(), time.time() - PENDING_STALE))

    def _idle(self, c: Any, m: Any, now: float) -> bool:
        """Whether a teammate can be given work it wasn't chosen for by name."""
        from .store import TURN_HOLD

        pid = m["member_id"]
        if self._availability(c, m, now) not in ("live", "offline", "stopped"):
            return False
        if c.execute("SELECT 1 FROM tasks WHERE owner_id = ? AND state IN ('active', 'waiting', 'blocked')", (pid,)).fetchone():
            return False
        p = c.execute("SELECT * FROM participants WHERE id = ?", (pid,)).fetchone()
        if self._is_online(p, now) and p["turn_events"] and p["turn_busy_at"] is not None and now - p["turn_busy_at"] < TURN_HOLD:
            return False
        given = c.execute("SELECT MAX(updated_at) FROM team_launches WHERE member_id = ? AND state = 'started'", (pid,)).fetchone()[0]
        return (given is None or now - given > ASSIGN_HOLD or c.execute(
            "SELECT 1 FROM tasks WHERE owner_id = ? AND finished_at > ?", (pid, given)).fetchone() is not None)

    def _is_teammate(self, c: Any, pid: str) -> bool:
        return c.execute("SELECT 1 FROM team_members WHERE member_id = ? AND retired_at IS NULL", (pid,)).fetchone() is not None

    def _availability(self, c: Any, m: Any, now: float) -> str:
        if m["retired_at"] is not None:
            return "retired"
        if c.execute("SELECT 1 FROM team_launches WHERE member_id = ? AND state IN ('pending', 'launching')",
                     (m["member_id"],)).fetchone():
            return "starting"
        p = c.execute("SELECT * FROM participants WHERE id = ?", (m["member_id"],)).fetchone()
        if p is not None and self._is_online(p, now):
            return "stopping" if m["state"] == "stopping" else "live"
        if m["state"] == "stopped":
            return "stopped"
        try:
            self._resume_target(c, p)
            return "offline"
        except Exception:
            return "missing"

    def _member_dict(self, c: Any, m: Any, now: float) -> dict[str, Any]:
        p = c.execute("SELECT * FROM participants WHERE id = ?", (m["member_id"],)).fetchone()
        tasks = [f"T{r['id']}" for r in c.execute(
            "SELECT id FROM tasks WHERE owner_id = ? AND state IN ('active', 'waiting', 'blocked') ORDER BY id", (m["member_id"],))]
        return {
            "member_id": m["member_id"], "lead_id": m["lead_id"],
            "username": p["username"] if p is not None else None,
            "name": (p["username"] or p["id"]) if p is not None else m["member_id"],
            "availability": self._availability(c, m, now),
            "application": (p["application"] if p is not None else None) or m["application"] or None,
            "responsibilities": (p["responsibilities"] if p is not None else None) or m["responsibilities"] or None,
            "harness": p["harness"] if p is not None else None, "host": p["host"] if p is not None else None,
            "describes_itself": p["description"] if p is not None else None,
            "open_tasks": tasks,
            "last_active": p["last_seen"] if p is not None else None,
        }

    def list_teammates(self, lead: str, application: str | None = None, availability: str | None = None) -> list[dict[str, Any]]:

        now = time.time()
        with self.tx() as c:
            self._require(c, lead, "team.view", what="listing teammates")
            rows = c.execute("SELECT * FROM team_members ORDER BY created_at").fetchall() if lead == HUMAN_ID else \
                c.execute("SELECT * FROM team_members WHERE lead_id = ? ORDER BY created_at", (lead,)).fetchall()
            if lead != HUMAN_ID and not rows:
                # A teammate sees its own team: its lead and the others.
                mine = c.execute("SELECT lead_id FROM team_members WHERE member_id = ? AND retired_at IS NULL", (lead,)).fetchone()
                if mine is not None:
                    rows = c.execute("SELECT * FROM team_members WHERE lead_id = ? ORDER BY created_at", (mine["lead_id"],)).fetchall()
            out = [self._member_dict(c, m, now) for m in rows]
        if application:
            out = [m for m in out if (m["application"] or "").lower() == application.lower()]
        if availability:
            out = [m for m in out if m["availability"] == availability]
        return out

    def add_teammate(self, lead_id: str, member_id: str, actor: str = HUMAN_ID) -> dict[str, Any]:
        """The operator puts an existing agent on a lead's team, or moves it to another lead."""
        from .store import NotFound, RelayError

        with self.tx() as c:
            for pid in (lead_id, member_id):
                if c.execute("SELECT 1 FROM participants WHERE id = ? AND kind = 'agent'", (pid,)).fetchone() is None:
                    raise NotFound(f"no agent {pid!r}")
            if lead_id == member_id:
                raise RelayError("a lead can't be its own teammate")
            if self._is_teammate(c, lead_id):
                raise RelayError(f"{lead_id} is itself a teammate; teams don't nest")
            now_on = c.execute("SELECT lead_id FROM team_members WHERE member_id = ? AND retired_at IS NULL", (member_id,)).fetchone()
            limit = self._team_size(c)
            if (now_on is None or now_on["lead_id"] != lead_id) and self._roster_used(c, lead_id) >= limit:
                raise RelayError(f"that roster is full ({limit} teammates); retire one first")
            c.execute("INSERT INTO team_members (member_id, lead_id, state, created_at) VALUES (?, ?, 'active', ?)"
                      " ON CONFLICT(member_id) DO UPDATE SET lead_id = excluded.lead_id, retired_at = NULL",
                      (member_id, lead_id, time.time()))
            self._audit(c, actor, "team.member", {"member": member_id, "lead": lead_id})
        self._emit("participants", {})
        return next(m for m in self.list_teammates(HUMAN_ID) if m["member_id"] == member_id)

    def retire_teammate(self, member_id: str, actor: str = HUMAN_ID) -> None:
        """Off the roster for selection, history kept. The operator's action (or the lead's)."""
        from .store import Forbidden, NotFound

        with self.tx() as c:
            m = c.execute("SELECT * FROM team_members WHERE member_id = ?", (member_id,)).fetchone()
            if m is None:
                raise NotFound(f"{member_id} is on no team")
            if actor != HUMAN_ID and actor != m["lead_id"]:
                raise Forbidden(f"{member_id} is not on your team", "team.stop")
            c.execute("UPDATE team_members SET retired_at = ? WHERE member_id = ?", (time.time(), member_id))
            self._audit(c, actor, "team.retired", {"member": member_id})
        self._emit("participants", {})

    # -- starting -------------------------------------------------------------------------------

    def start_teammate(self, lead: str, mode: str, idempotency_key: str, member_id: str | None = None,
                       harness: str | None = None, brief: str = "", application: str | None = None) -> dict[str, Any]:
        """auto: hire while the roster has room, else any idle teammate; existing: a named teammate;
        random: any idle teammate of yours that can come back; new: hire one. A live teammate is
        reused, an offline one resumed in its own conversation. The same key returns the same launch,
        whatever has changed since. One transaction decides and reserves the place, so requests at
        the same time can't overfill a roster."""
        from .store import Forbidden, NotFound, RelayError

        if mode not in MODES:
            raise RelayError(f"mode is one of {', '.join(MODES)}")
        key = one_line(idempotency_key)[:80]
        if not key:
            raise RelayError("an idempotency_key is required, so a retry can't start a second teammate")
        brief = (brief or "").strip()[:4000]
        now = time.time()
        with self.tx() as c:
            if (prev := c.execute("SELECT * FROM team_launches WHERE lead_id = ? AND request_key = ?", (lead, key)).fetchone()):
                return self._launch_dict(c, prev)
            if self._is_teammate(c, lead):
                raise Forbidden("teammates can't start teammates; ask your lead", "team.spawn")
            self._expire_launches(c)
            used, limit = self._roster_used(c, lead), self._team_size(c)
            hiring = mode == "new" or (mode == "auto" and used < limit)
            if mode == "auto" and hiring and not harness and used and not self._lead_home(c, lead)["folder"]:
                hiring = False  # it can't hire anyone, but has teammates
            self._require(c, lead, "team.spawn" if hiring else "team.resume", what="starting a teammate")
            if mode == "new" and used >= limit:
                raise RelayError(f"your roster is full ({used} of {limit}, stopped teammates and hires under way included). Use mode auto or random"
                                 " for one who is idle, or mode existing for a particular one")
            member = None
            if mode == "existing":
                member = c.execute("SELECT * FROM team_members WHERE member_id = ? AND retired_at IS NULL", (member_id,)).fetchone()
                if member is None or member["lead_id"] != lead:
                    raise NotFound(f"{member_id} is not on your team")
            elif not hiring:
                pool = []
                for m in c.execute("SELECT * FROM team_members WHERE lead_id = ? AND retired_at IS NULL", (lead,)):
                    p = c.execute("SELECT * FROM participants WHERE id = ?", (m["member_id"],)).fetchone()
                    if application and ((p["application"] if p else None) or m["application"] or "").lower() != application.lower():
                        continue
                    if self._idle(c, m, now):
                        pool.append(m)
                if not pool:
                    return {"launch_id": None, "mode": mode, "state": "no_candidate", "member_id": None, "harness": None, "host": None, "hired": False,
                            "detail": f"no teammate of yours is idle ({used} of {limit} places on your roster are taken)"}
                member = pool[secrets.randbelow(len(pool))]
            if member is not None:
                availability = self._availability(c, member, now)
                p = c.execute("SELECT * FROM participants WHERE id = ?", (member["member_id"],)).fetchone()
                if availability in ("starting", "stopping"):
                    raise RelayError(f"{member['member_id']} is {availability} right now. "
                                     + ("Send the work as a direct message, which it reads once it is up" if availability == "starting"
                                        else "Try again in about 20 seconds"))
                if availability == "live":
                    lid = self._new_launch(c, lead, key, mode, member["member_id"], None, "started", brief, now)
                    self._send_brief(c, lead, member["member_id"], brief)
                else:
                    target = self._resume_target(c, p)  # raises if it can't be resumed
                    lid = self._new_launch(c, lead, key, mode, member["member_id"], None, "pending", brief, now,
                                           host=target["host"], agent=target["agent"], cwd=target["cwd"], conv=target["conv"])
                    c.execute("UPDATE team_members SET state = 'active' WHERE member_id = ?", (member["member_id"],))
            else:
                agent, home = self._pick_harness(c, lead, harness), self._lead_home(c, lead)
                if not home["host"] or not home["folder"]:
                    raise RelayError(f"Relay doesn't know the folder you work in, so it can't start a teammate there. Ask {OPERATOR} to set it under Teams in Relay's settings")
                lid = self._new_launch(c, lead, key, mode, None, agent, "pending", brief, now,
                                       host=home["host"], agent=agent, cwd=home["folder"], application=application)
            self._audit(c, lead, "team.start", {"launch": lid, "mode": mode, "member": member["member_id"] if member else None})
            out = self._launch_dict(c, c.execute("SELECT * FROM team_launches WHERE id = ?", (lid,)).fetchone())
        self._flush_emits()
        self._emit("participants", {})
        return out

    def _flush_emits(self) -> None:
        for msg in getattr(self, "_pending_emits", []):
            self._emit("message", msg)
        self._pending_emits = []

    def _new_launch(self, c: Any, lead: str, key: str, mode: str, member: str | None, hired: str | None, state: str,
                    brief: str, now: float, host: str | None = None, agent: str | None = None, cwd: str | None = None,
                    conv: str | None = None, application: str | None = None) -> str:
        """`hired`: the harness of a new teammate, kept in the column `profile`; None for one that exists."""
        lid = "lch_" + secrets.token_hex(4)
        c.execute("INSERT INTO team_launches (id, lead_id, request_key, mode, member_id, profile, host, agent, cwd,"
                  " conversation_id, application, brief, state, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (lid, lead, key, mode, member, hired, host, agent, cwd, conv, application or "", brief, state, now, now))
        return lid

    def _send_brief(self, c: Any, lead: str, member: str, brief: str) -> None:
        """The assignment, as an immediate DM from the lead: it wakes an idle teammate where its
        harness can be woken, else waits in its inbox."""
        if not brief:
            return
        cid = self._dm(c, lead, member, create=True)
        msg = self._insert_message(c, cid, lead, brief, "immediate", recipient=member)  # queues the wake
        self._pending_emits = getattr(self, "_pending_emits", []) + [msg]

    def _launch_dict(self, c: Any, r: Any) -> dict[str, Any]:
        return {"launch_id": r["id"], "mode": r["mode"], "state": r["state"], "member_id": r["member_id"],
                "harness": r["agent"], "host": r["host"], "detail": r["detail"] or None, "hired": r["profile"] is not None,
                "created_at": r["created_at"], "updated_at": r["updated_at"]}

    def get_launch_status(self, lead: str, launch_id: str) -> dict[str, Any]:
        from .store import NotFound

        with self.tx() as c:
            self._expire_launches(c)
            r = c.execute("SELECT * FROM team_launches WHERE id = ? OR (lead_id = ? AND request_key = ?)",
                          (launch_id, lead, launch_id)).fetchone()
            if r is None or (lead != HUMAN_ID and r["lead_id"] != lead):
                raise NotFound(f"no launch {launch_id!r}")
            return self._launch_dict(c, r)

    # -- stopping -------------------------------------------------------------------------------

    def stop_teammate(self, lead: str, member_id: str) -> dict[str, Any]:
        """Close a teammate's terminal. It stays on the roster and can be resumed later. Reported
        stopped once its host confirms the session is gone."""
        from .store import Forbidden, NotFound, RelayError

        with self.tx() as c:
            m = c.execute("SELECT * FROM team_members WHERE member_id = ? AND retired_at IS NULL", (member_id,)).fetchone()
            if m is None or (lead != HUMAN_ID and m["lead_id"] != lead):
                raise NotFound(f"{member_id} is not on your team")
            if lead != HUMAN_ID:
                if self._is_teammate(c, lead):
                    raise Forbidden("teammates can't stop teammates", "team.stop")
                self._require(c, lead, "team.stop", what="stopping a teammate")
            p = c.execute("SELECT * FROM participants WHERE id = ?", (member_id,)).fetchone()
            if not p["sb_session_id"] or not p["host"]:
                raise RelayError(f"{member_id} isn't running in a Switchboard terminal Relay knows of")
            c.execute("UPDATE team_members SET state = 'stopping', stop_session_id = ?, stop_requested_at = ? WHERE member_id = ?",
                      (p["sb_session_id"], time.time(), member_id))
            self._audit(c, lead, "team.stop", {"member": member_id, "session": p["sb_session_id"]})
        self._emit("participants", {})
        return {"member_id": member_id, "state": "stopping",
                "detail": "its host closes the terminal at its next check-in (about 10 seconds); the roster keeps it"}

    # -- the host side (called with each Switchboard inventory) ---------------------------------

    def team_requests(self, host: str, sessions: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Settle what the inventory shows, then return the launches and stops `host` should
        carry out now."""
        now = time.time()
        running = {s.get("id"): s for s in sessions if s.get("status", "running") == "running"}
        by_key = {s["idempotencyKey"]: s.get("id") for s in sessions if s.get("idempotencyKey")}
        launches, stops, briefs, prompts = [], [], [], []
        with self.tx() as c:
            self._expire_launches(c)
            # A launch whose answer got lost: Switchboard keeps the launch ID with the session.
            for r in c.execute("SELECT * FROM team_launches WHERE host = ? AND sb_session_id IS NULL AND (state = 'launching'"
                               " OR (state = 'failed' AND updated_at > ?))", (host, now - LAUNCH_STALE)).fetchall():
                if (sid := by_key.get(r["id"])) is not None and (r["state"] == "launching" or sid in running):
                    c.execute("UPDATE team_launches SET sb_session_id = ?, state = 'launching', detail = NULL, updated_at = ? WHERE id = ?", (sid, now, r["id"]))
            # A launched session that has shown up as a Relay participant: it is the teammate.
            for r in c.execute("SELECT * FROM team_launches WHERE host = ? AND state = 'launching'", (host,)).fetchall():
                p = c.execute("SELECT * FROM participants WHERE sb_session_id = ? AND host = ? AND kind = 'agent'",
                              (r["sb_session_id"], host)).fetchone() if r["sb_session_id"] else None
                if p is not None and (r["member_id"] is None or r["member_id"] == p["id"]):
                    if r["member_id"] is None:
                        c.execute("INSERT INTO team_members (member_id, lead_id, profile, application, state, created_at)"
                                  " VALUES (?, ?, ?, ?, 'active', ?) ON CONFLICT(member_id) DO NOTHING",
                                  (p["id"], r["lead_id"], r["profile"], r["application"], now))
                        if r["application"] and not p["application"]:
                            c.execute("UPDATE participants SET application = ? WHERE id = ?", (r["application"], p["id"]))
                    c.execute("UPDATE team_launches SET state = 'started', member_id = ?, detail = NULL, updated_at = ? WHERE id = ?",
                              (p["id"], now, r["id"]))
                elif r["sb_session_id"] and r["sb_session_id"] not in running and now - r["updated_at"] > 30:
                    c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                              ("the session exited before it reached Relay", now, r["id"]))
                elif r["sb_session_id"] in running:
                    if r["member_id"] is None:
                        prompts.append({"launch_id": r["id"], "session_id": r["sb_session_id"], "text": self._first_prompt(c, r)})
                    if now - r["updated_at"] > LAUNCH_STALE and not r["detail"]:  # it may still join, so its place stays taken
                        c.execute("UPDATE team_launches SET detail = ? WHERE id = ?",
                                  ("its terminal is open but hasn't joined Relay yet; it may be waiting for an answer there", r["id"]))
                elif now - r["updated_at"] > LAUNCH_STALE:
                    c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                              ("its host shows no terminal for it", now, r["id"]))
            # Briefs of started teammates: sent once the session listens for immediate delivery
            # (an idle interactive session only starts on a wake), or after BRIEF_WAIT anyway.
            for r in c.execute("SELECT l.*, p.wake_listener_at FROM team_launches l JOIN participants p"
                               " ON p.id = l.member_id WHERE l.host = ? AND l.state = 'started' AND l.brief != ''",
                               (host,)).fetchall():
                if r["wake_listener_at"] or now - r["updated_at"] > BRIEF_WAIT:
                    self._send_brief(c, r["lead_id"], r["member_id"], r["brief"])
                    c.execute("UPDATE team_launches SET brief = '' WHERE id = ?", (r["id"],))
                    briefs.append(r["id"])
            # Stops: confirmed once the session is no longer running.
            for m in c.execute("SELECT tm.* FROM team_members tm JOIN participants p ON p.id = tm.member_id"
                               " WHERE tm.state = 'stopping' AND p.host = ?", (host,)).fetchall():
                if m["stop_session_id"] not in running:
                    c.execute("UPDATE team_members SET state = 'stopped' WHERE member_id = ?", (m["member_id"],))
                else:
                    stops.append({"member_id": m["member_id"], "session_id": m["stop_session_id"]})
            for r in c.execute("SELECT * FROM team_launches WHERE host = ? AND state = 'pending' ORDER BY created_at", (host,)):
                body = {"launch_id": r["id"], "agent": r["agent"], "cwd": r["cwd"], "conversation_id": r["conversation_id"]}
                launches.append(body)
                c.execute("UPDATE team_launches SET state = 'launching', updated_at = ? WHERE id = ?", (now, r["id"]))
        self._flush_emits()
        if briefs or launches or stops:
            self._emit("participants", {})
        return {"launches": launches, "stops": stops, "prompts": prompts}

    def _first_prompt(self, c: Any, launch: Any) -> str:
        """What starts a hire's conversation. A new session isn't one until its first prompt (Harness Bridge),
        and only a conversation can join Relay, so the brief itself can't be the first thing it hears. Asked
        for at every inventory until it has joined; the same launch gives the same prompt, delivered once."""
        lead = c.execute("SELECT username FROM participants WHERE id = ?", (launch["lead_id"],)).fetchone()["username"]
        who = f"@{lead} ({launch['lead_id']})" if lead else launch["lead_id"]
        return (f"Relay started this session because {who} hired you as a teammate. Your assignment comes from them as a direct message"
                " in Relay within about a minute. There is nothing to do before that, so end this turn now.")

    def launch_result(self, launch_id: str, ok: bool, session_id: str | None = None, error: str | None = None,
                      uncertain: bool = False) -> dict[str, Any]:
        """`uncertain`: Switchboard was asked but didn't answer, so the host's next inventories decide."""
        with self.tx() as c:
            r = c.execute("SELECT * FROM team_launches WHERE id = ?", (launch_id,)).fetchone()
            if r is None:
                return {"known": False}
            if r["state"] == "started":  # it joined before this arrived
                return {"known": True}
            if uncertain:
                pass
            elif ok:
                c.execute("UPDATE team_launches SET sb_session_id = ?, updated_at = ? WHERE id = ?", (session_id, time.time(), launch_id))
            else:
                c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                          ((error or "launch failed")[:500], time.time(), launch_id))
        self._emit("participants", {})
        return {"known": True}
