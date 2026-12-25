"""When to log that Relay's server can't be reached.

relay-bridge and relay-switchboard-sync retry by themselves, so a restart of the server costs them a
request or two and is nobody's problem. Only an outage that lasts is logged: once when it has gone on
for OUTAGE_AFTER, and once when it is over, however many sessions notice it.
"""

from __future__ import annotations

import logging
import time

import httpx

OUTAGE_AFTER = 15.0  # seconds
# The server is down or the connection to it broke. A request that timed out is not in here: the
# server is up then, and something else is wrong.
_DOWN = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.WriteError, httpx.CloseError,
         httpx.RemoteProtocolError)
_PROXY_DOWN = (502, 503, 504)  # what the tailnet proxy answers while the server is down


def is_down(e: Exception) -> bool:
    return isinstance(e, _DOWN) or (isinstance(e, httpx.HTTPStatusError) and e.response.status_code in _PROXY_DOWN)


class Outage:
    def __init__(self, log: logging.Logger):
        self.log = log
        self.since: float | None = None  # the first failure since Relay last answered
        self.logged = False

    def answered(self) -> None:
        if self.logged and self.since is not None:
            self.log.info("Relay answers again, after %d s", time.monotonic() - self.since)
        self.since, self.logged = None, False

    def failed(self, e: Exception) -> bool:
        """Takes note of a failed request. False if it isn't an outage: the caller logs it."""
        if not is_down(e):
            return False
        now = time.monotonic()
        if self.since is None:
            self.since = now
        elif not self.logged and now - self.since >= OUTAGE_AFTER:
            self.logged = True
            self.log.warning("Relay can't be reached for %d s now, still trying: %r", now - self.since, e)
        return True
