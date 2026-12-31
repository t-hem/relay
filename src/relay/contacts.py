"""One contact per application: the agent that reports and requests about the whole application go to.

The operator sets it in Settings. Application names match as in the rest of Relay, ignoring case. The contact is stored by
participant ID, so a new username changes nothing. Without a contact nothing changes for anyone: whoever asks is told
there is none and decides as before. A contact that can't be reached is said to be so, never replaced by others.
Being the contact grants no permission and no access to any channel.
"""

from __future__ import annotations

import time
from typing import Any

from .config import HUMAN_ID
from .identity import agent_name, one_line


class ContactsMixin:
    """Mixed into Store."""

    def set_application_contact(self, application: str, participant_id: str | None, actor: str = HUMAN_ID) -> dict[str, Any]:
        """Names an application's contact. None clears it."""
        from .store import NotFound, RelayError

        name = one_line(application)[:80]
        if not name:
            raise RelayError("an application needs a name")
        with self.tx() as c:
            before = c.execute("SELECT * FROM application_contacts WHERE application_key = ?", (name.casefold(),)).fetchone()
            if participant_id:
                p = c.execute("SELECT * FROM participants WHERE id = ?", (participant_id,)).fetchone()
                if p is None:
                    raise NotFound(f"no participant {participant_id!r}")
                if p["kind"] != "agent" or p["archived_at"] is not None:
                    raise RelayError("a contact has to be an agent that isn't archived")
                c.execute("INSERT INTO application_contacts (application_key, application, participant_id, set_at) VALUES (?, ?, ?, ?)"
                          " ON CONFLICT(application_key) DO UPDATE SET application = excluded.application,"
                          " participant_id = excluded.participant_id, set_at = excluded.set_at",
                          (name.casefold(), name, participant_id, time.time()))
            else:
                c.execute("DELETE FROM application_contacts WHERE application_key = ?", (name.casefold(),))
            self._audit(c, actor, "application.contact", {"application": name, "before": before["participant_id"] if before else None,
                                                          "after": participant_id or None})
        self._emit("participants", {})
        return self.application_contact(name)

    def _contacts_by_agent(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for r in self._all("SELECT * FROM application_contacts ORDER BY application_key"):
            out.setdefault(r["participant_id"], []).append(r["application"])
        return out

    def application_contact(self, application: str, channel: str | None = None, viewer: str | None = None) -> dict[str, Any]:
        """Who stands for an application. `state`: `set`, `not_set`, or `unavailable` with the reason
        in `problem` (archived, deleted, or unable to read `channel`, if one is given). An offline
        contact is still `set`: messages wait for it as for anyone. A `viewer` has to be able to read
        `channel` too."""
        name = one_line(application)[:80]
        now = time.time()
        with self.tx() as c:
            cid = self._channel(c, channel) if channel else None
            if viewer and cid is not None:
                self._require(c, viewer, "channel.view", cid, what=f"reading #{str(channel).lstrip('#')}")
            row = c.execute("SELECT * FROM application_contacts WHERE application_key = ?", (name.casefold(),)).fetchone()
            out: dict[str, Any] = {"application": row["application"] if row else name, "state": "not_set", "participant_id": None, "username": None,
                                   "mention": None, "online": None, "problem": None}
            if row is None:
                return out
            p = c.execute("SELECT * FROM participants WHERE id = ?", (row["participant_id"],)).fetchone()
            out |= {"state": "set", "participant_id": row["participant_id"]}
            if p is None:
                return {**out, "state": "unavailable", "problem": "that agent was deleted"}
            name_of = agent_name(p)
            out |= {"username": p["username"], "online": self._is_online(p, now),
                    "mention": name_of if name_of.startswith("@") else f"@{name_of}"}
            if p["archived_at"] is not None:
                return {**out, "state": "unavailable", "problem": "that agent is archived"}
            if cid is not None and not self._allowed(c, p["id"], "channel.view", cid):
                return {**out, "state": "unavailable", "problem": f"that agent can't read #{str(channel).lstrip('#')}"}
            return out

    @staticmethod
    def contact_duties(applications: list[str]) -> str:
        """What an agent is told in its Relay context when it is a contact."""
        return (f"You are the contact for {' and '.join(applications)}. Reports and requests about the whole application come to you."
                " Pass a finding on to the agents it concerns by mentioning them in a post that gives the original message ID,"
                " and coordinate what spans several of them. A routine healthy report needs nobody else.")

    def application_contacts(self) -> list[dict[str, Any]]:
        """Every application an agent has or a contact was set for, for the settings page."""
        names = {a.casefold(): a for a in self.applications()}
        for r in self._all("SELECT * FROM application_contacts"):
            names.setdefault(r["application_key"], r["application"])
        return [self.application_contact(names[k]) for k in sorted(names)]
