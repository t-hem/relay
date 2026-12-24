"""Teams: a lead's durable roster of teammates, and starting, resuming and stopping them.

The roster lives here, apart from any session: a teammate stays on it while stopped, offline or
on another host. A running teammate is an ordinary interactive session started through the host's
Switchboard (the execution connector): Relay queues the launch or stop, the host's sync loop
carries it out with the local daemon's own token, and reports back. No model ever sees that
token, and nothing here creates Switchboard tasks, changes persistence (Switchboard's), restarts a
teammate on its own, or starts one because a message arrived.

Only profiles Thomas approved (host, Switchboard agent, folder) can start new teammates. A lead
manages only its own team (team.spawn / team.resume / team.stop plus ownership), teammates can't
run teams of their own, and finishing a task never stops anyone.
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from .identity import one_line

MODES = ("existing", "random", "new")
SB_HARNESS = {"claude-code": "claude", "codex": "codex", "vibe": "vibe", "pi": "pi"}  # Relay → Switchboard names
LAUNCH_STALE = 300  # a launch with no session after this long is reported failed
BRIEF_WAIT = 60     # a new teammate's brief waits this long for its wake listener, then goes to its inbox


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

    # -- execution profiles (Thomas) ------------------------------------------------------------

    def list_profiles(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._all("SELECT * FROM execution_profiles ORDER BY name")]

    def save_profile(self, name: str, host: str, agent: str, cwd: str, description: str = "") -> dict[str, Any]:
        from .identity import HANDLE
        from .store import RelayError

        name = name.strip().lower()
        if not HANDLE.match(name):
            raise RelayError("a profile name is 2-24 letters, digits, _ or -")
        if not host.strip() or not agent.strip() or not cwd.strip().startswith(("/", "~")):
            raise RelayError("a profile needs a host, a Switchboard agent (e.g. claude) and an absolute folder")
        with self.tx() as c:
            c.execute("INSERT INTO execution_profiles (name, host, agent, cwd, description, created_at) VALUES (?, ?, ?, ?, ?, ?)"
                      " ON CONFLICT(name) DO UPDATE SET host = excluded.host, agent = excluded.agent, cwd = excluded.cwd,"
                      " description = excluded.description",
                      (name, host.strip(), agent.strip(), cwd.strip(), one_line(description)[:200], time.time()))
            self._audit(c, "thomas", "profile.saved", {"profile": name, "host": host, "agent": agent})
        return next(p for p in self.list_profiles() if p["name"] == name)

    def delete_profile(self, name: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM execution_profiles WHERE name = ?", (name,))
            self._audit(c, "thomas", "profile.deleted", {"profile": name})

    # -- roster ---------------------------------------------------------------------------------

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
            "profile": m["profile"], "open_tasks": tasks,
            "last_active": p["last_seen"] if p is not None else None,
        }

    def list_teammates(self, lead: str, application: str | None = None, availability: str | None = None) -> list[dict[str, Any]]:
        from .store import HUMAN_ID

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

    def add_teammate(self, lead_id: str, member_id: str, profile: str | None = None, actor: str = "thomas") -> dict[str, Any]:
        """Thomas puts an existing agent on a lead's team, or moves it to another lead."""
        from .store import NotFound, RelayError

        with self.tx() as c:
            for pid in (lead_id, member_id):
                if c.execute("SELECT 1 FROM participants WHERE id = ? AND kind = 'agent'", (pid,)).fetchone() is None:
                    raise NotFound(f"no agent {pid!r}")
            if lead_id == member_id:
                raise RelayError("a lead can't be its own teammate")
            if self._is_teammate(c, lead_id):
                raise RelayError(f"{lead_id} is itself a teammate; teams don't nest")
            c.execute("INSERT INTO team_members (member_id, lead_id, profile, state, created_at) VALUES (?, ?, ?, 'active', ?)"
                      " ON CONFLICT(member_id) DO UPDATE SET lead_id = excluded.lead_id, retired_at = NULL",
                      (member_id, lead_id, profile, time.time()))
            self._audit(c, actor, "team.member", {"member": member_id, "lead": lead_id})
        self._emit("participants", {})
        return next(m for m in self.list_teammates("thomas") if m["member_id"] == member_id)

    def retire_teammate(self, member_id: str, actor: str = "thomas") -> None:
        """Off the roster for selection, history kept. Thomas's action (or the lead's)."""
        from .store import HUMAN_ID, Forbidden, NotFound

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
                       profile: str | None = None, brief: str = "", application: str | None = None) -> dict[str, Any]:
        """existing: a named teammate; random: any idle teammate of yours that can come back;
        new: hire one from an approved profile (explicit only). A live teammate is reused, an
        offline one resumed in its own conversation. The same key returns the same launch."""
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
            self._require(c, lead, "team.spawn" if mode == "new" else "team.resume", what="starting a teammate")
            member = None
            if mode == "existing":
                member = c.execute("SELECT * FROM team_members WHERE member_id = ? AND retired_at IS NULL", (member_id,)).fetchone()
                if member is None or member["lead_id"] != lead:
                    raise NotFound(f"{member_id} is not on your team")
            elif mode == "random":
                pool = []
                for m in c.execute("SELECT * FROM team_members WHERE lead_id = ? AND retired_at IS NULL", (lead,)):
                    p = c.execute("SELECT * FROM participants WHERE id = ?", (m["member_id"],)).fetchone()
                    if application and ((p["application"] if p else None) or m["application"] or "").lower() != application.lower():
                        continue
                    busy = c.execute("SELECT 1 FROM tasks WHERE owner_id = ? AND state IN ('active', 'waiting', 'blocked')",
                                     (m["member_id"],)).fetchone()
                    if busy or self._availability(c, m, now) not in ("live", "offline", "stopped"):
                        continue
                    pool.append(m)
                if not pool:
                    out = {"launch_id": None, "state": "no_candidate",
                           "detail": "no idle teammate of yours can take it; name one, or hire with mode new"}
                    return out
                member = pool[secrets.randbelow(len(pool))]
            if member is not None:
                availability = self._availability(c, member, now)
                p = c.execute("SELECT * FROM participants WHERE id = ?", (member["member_id"],)).fetchone()
                if availability in ("live", "stopping"):
                    lid = self._new_launch(c, lead, key, mode, member["member_id"], None, "started", brief, now)
                    self._send_brief(c, lead, member["member_id"], brief)
                else:
                    target = self._resume_target(c, p)  # raises if it can't be resumed
                    lid = self._new_launch(c, lead, key, mode, member["member_id"], None, "pending", brief, now,
                                           host=target["host"], agent=target["agent"], cwd=target["cwd"], conv=target["conv"])
                    c.execute("UPDATE team_members SET state = 'active' WHERE member_id = ?", (member["member_id"],))
            else:
                prof = c.execute("SELECT * FROM execution_profiles WHERE name = ?", (profile or "",)).fetchone()
                if prof is None:
                    names = [r["name"] for r in c.execute("SELECT name FROM execution_profiles ORDER BY name")]
                    raise RelayError(f"no approved profile {profile!r}; approved: {', '.join(names) or 'none (ask Thomas)'}")
                lid = self._new_launch(c, lead, key, mode, None, prof["name"], "pending", brief, now,
                                       host=prof["host"], agent=prof["agent"], cwd=prof["cwd"], application=application)
            self._audit(c, lead, "team.start", {"launch": lid, "mode": mode, "member": member["member_id"] if member else None})
            out = self._launch_dict(c, c.execute("SELECT * FROM team_launches WHERE id = ?", (lid,)).fetchone())
        self._flush_emits()
        self._emit("participants", {})
        return out

    def _flush_emits(self) -> None:
        for msg in getattr(self, "_pending_emits", []):
            self._emit("message", msg)
        self._pending_emits = []

    def _new_launch(self, c: Any, lead: str, key: str, mode: str, member: str | None, profile: str | None, state: str,
                    brief: str, now: float, host: str | None = None, agent: str | None = None, cwd: str | None = None,
                    conv: str | None = None, application: str | None = None) -> str:
        lid = "lch_" + secrets.token_hex(4)
        c.execute("INSERT INTO team_launches (id, lead_id, request_key, mode, member_id, profile, host, agent, cwd,"
                  " conversation_id, application, brief, state, created_at, updated_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (lid, lead, key, mode, member, profile, host, agent, cwd, conv, application or "", brief, state, now, now))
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
                "profile": r["profile"], "host": r["host"], "detail": r["detail"] or None,
                "created_at": r["created_at"], "updated_at": r["updated_at"]}

    def get_launch_status(self, lead: str, launch_id: str) -> dict[str, Any]:
        from .store import HUMAN_ID, NotFound

        with self.tx() as c:
            r = c.execute("SELECT * FROM team_launches WHERE id = ? OR (lead_id = ? AND request_key = ?)",
                          (launch_id, lead, launch_id)).fetchone()
            if r is None or (lead != HUMAN_ID and r["lead_id"] != lead):
                raise NotFound(f"no launch {launch_id!r}")
            return self._launch_dict(c, r)

    # -- stopping -------------------------------------------------------------------------------

    def stop_teammate(self, lead: str, member_id: str) -> dict[str, Any]:
        """Close a teammate's terminal. It stays on the roster and can be resumed later. Reported
        stopped once its host confirms the session is gone."""
        from .store import HUMAN_ID, Forbidden, NotFound, RelayError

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
        launches, stops, briefs = [], [], []
        with self.tx() as c:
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
                    c.execute("UPDATE team_launches SET state = 'started', member_id = ?, updated_at = ? WHERE id = ?",
                              (p["id"], now, r["id"]))
                elif r["sb_session_id"] and r["sb_session_id"] not in running and now - r["updated_at"] > 30:
                    c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                              ("the session exited before it reached Relay", now, r["id"]))
                elif now - r["updated_at"] > LAUNCH_STALE:
                    c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                              ("no Relay identity appeared within 5 minutes; check that terminal", now, r["id"]))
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
        return {"launches": launches, "stops": stops}

    def launch_result(self, launch_id: str, ok: bool, session_id: str | None = None, error: str | None = None) -> dict[str, Any]:
        with self.tx() as c:
            r = c.execute("SELECT * FROM team_launches WHERE id = ?", (launch_id,)).fetchone()
            if r is None:
                return {"known": False}
            if ok:
                c.execute("UPDATE team_launches SET sb_session_id = ?, updated_at = ? WHERE id = ?", (session_id, time.time(), launch_id))
            else:
                c.execute("UPDATE team_launches SET state = 'failed', detail = ?, updated_at = ? WHERE id = ?",
                          ((error or "launch failed")[:500], time.time(), launch_id))
        self._emit("participants", {})
        return {"known": True}
