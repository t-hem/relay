"""Loaded into the eval Relay server only: lets a harness whose session ID can't be chosen up
front (Pi, Codex) become the participant a scenario seeded for it. The first session start of
that harness with an unknown session ID is recorded as that participant's session. Never used by
the real server."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path


def install() -> None:
    from relay.store import Store

    path = Path(os.environ["RELAY_EVAL_ADOPT"])
    original = Store.session_start

    def session_start(self, harness, host, session_id, *args, **kw):
        if path.exists():
            want = json.loads(path.read_text())
            known = self._one("SELECT 1 FROM harness_sessions WHERE harness = ? AND session_id = ?", (harness, session_id))
            if want["harness"] == harness and known is None:
                with self.tx() as c:
                    c.execute("INSERT INTO harness_sessions (harness, session_id, participant_id, cwd, created_at)"
                              " VALUES (?, ?, ?, '', ?)", (harness, session_id, want["participant_id"], time.time()))
                path.unlink()
        return original(self, harness, host, session_id, *args, **kw)

    Store.session_start = session_start
