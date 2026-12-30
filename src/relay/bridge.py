"""relay-bridge: Relay's per-host link to harness sessions through Harness Bridge bindings.

It finds the live bindings on this host (their registry records), subscribes to each as a
"relay" subscriber, and turns what the binding reports into the reports Relay's server already
takes from harness hooks: session start and end, turn start and end. In the other direction it
hands each immediate wake to the session with `deliver`, and keeps Relay's unread notice in the
session's context (`injectContext`). Nothing in here knows a harness: the adapter does that.

See docs/overhaul/PROGRESS.md, "Design: Relay on the Bridge".
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import time
from typing import Any

import httpx
from harness_bridge import BindingClient, BridgeError, ConnectionClosed, GapDetected, list_bindings

from . import config, procs, switchboard
from .outage import Outage, is_down

log = logging.getLogger("relay.bridge")

SCAN_EVERY = 3.0      # seconds between registry scans
CONFIRM_WAIT = 60.0   # a wake the harness has not confirmed by then is logged
UNCERTAIN_CODES = {"timeout", "unknown_outcome"}
NOTICE_EVERY = 5.0    # seconds between unread-notice checks
WAIT_TIMEOUT = 25.0   # the server's wake long-poll
KEEPALIVE = 2.0       # drop idle connections well before the server does (uvicorn: 5 s), so none is reused as it closes
# Bridge conversation.changed reasons -> Relay session-start sources.
SOURCES = {"start": "startup", "resume": "resume", "clear": "clear", "fork": "startup", "switch": "resume"}


class SessionLink:
    """One binding: its events go to Relay, Relay's wakes and notices come back."""

    def __init__(self, record: dict[str, Any], http: httpx.AsyncClient, host: str, outage: Outage | None = None):
        self.record = record
        self.outage = outage or Outage(log)  # shared by all sessions, so one outage is logged once
        self.http = http
        self.host = host
        self.harness = str(record["adapterId"])
        self.conversation: str | None = None
        self.binding: BindingClient | None = None
        self.scope: str | None = None  # how the unread notice is injected, if at all
        self._unshown: tuple[str, str] | None = None  # (conversation, notice) not yet in its context
        self._extras: list[tuple[str, str, str]] = []  # (conversation, slot, text), likewise
        self._failure_n = 0
        # The reminder of an open attention request that lies ready for the next turn. "" is not known:
        # the turn that has begun took it, unless it was put there a moment too late. Nor is it known after
        # connecting: the binding keeps what an earlier relay-bridge put there.
        self._waiting: str | None = ""
        self._noticing = asyncio.Lock()  # one notice at a time, so that an older answer can't replace a newer one
        self._wake_task: asyncio.Task[None] | None = None
        self._deliveries: dict[str, str] = {}  # Bridge delivery ID -> the conversation its wakes belong to
        # News of a delivery that came before Relay had its receipt: (state, detail, turn started).
        self._early: dict[str, tuple[str, str, bool]] = {}
        self._unconfirmed: dict[str, tuple[str, float]] = {}  # delivery -> its conversation and when to log it
        self._busy = False  # in a turn, as far as the harness has said

    # -- Relay's server -------------------------------------------------------------------------

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.http.post(path, json=body)
        try:
            r.raise_for_status()
        except httpx.HTTPStatusError as e:
            if not is_down(e):  # a refusal is an answer too
                self.outage.answered()
            raise
        self.outage.answered()
        return r.json()

    async def _start(self, conversation: str, source: str, snap: dict[str, Any], parent: str | None = None) -> None:
        self.conversation = conversation
        self._busy = snap.get("turn") == "busy"
        log.info("session %s: conversation %s (%s)", self.record.get("session", {}).get("id"), conversation, source)
        caps = self.binding.capabilities if self.binding else frozenset()
        await self._post("/v1/sessions/start", {
            "harness": self.harness, "host": self.host, "session_id": conversation, "source": source,
            # The harness process: Relay's MCP shim descends from it, which binds the shim to this
            # conversation until shims identify themselves through the binding (whoami).
            "ancestors": [int(self.record["harnessPid"])],
            "cwd": snap.get("cwd") or "", "model": snap.get("model") or "", "profile": snap.get("profile") or "",
            "parent_session_id": parent, "tools_revision": config.TOOLS_REVISION,
            "delivery_modes": ["immediate"] if "deliver" in caps else [],
            "wake_problem": "" if "deliver" in caps else "adapter unverified",
            "turn": snap.get("turn"),
        })
        await self._notice(start=True)
        if "deliver" in caps and (self._wake_task is None or self._wake_task.done()):
            self._wake_task = asyncio.ensure_future(self._wakes())

    async def _end(self, reason: str, had_activity: bool | None) -> None:
        if self.conversation is None:
            return
        await self._post("/v1/sessions/end", {"harness": self.harness, "session_id": self.conversation,
                                              "reason": reason, "had_activity": had_activity})

    async def _turn(self, state: str) -> None:
        self._busy = state == "start"
        if self.conversation is not None:
            await self._post("/v1/sessions/turn", {"harness": self.harness, "session_id": self.conversation, "state": state})

    async def _model(self, model: str | None) -> None:
        if model and self.conversation is not None:
            await self._post("/v1/sessions/model", {"harness": self.harness, "session_id": self.conversation, "model": model})

    async def _notice(self, turn: bool = False, start: bool = False) -> None:
        """Ask Relay what the agent should hear (new unread messages, identity, a username request)
        and put it in the session's context for its next action or turn."""
        async with self._noticing:
            await self._notice_now(turn, start)

    async def _notice_now(self, turn: bool, start: bool) -> None:
        if self.conversation is None or self.scope is None or self.binding is None:
            return
        said = await self._post("/v1/sessions/inbox", {"harness": self.harness, "session_id": self.conversation,
                                                       "turn": turn, "start": start, "split": True})
        # Relay gives each notice once, so keep it until the binding has taken it. A newer one
        # counts every unread message, so it replaces the one kept.
        if said.get("context"):
            self._unshown = (self.conversation, said["context"])
        if said.get("failures"):
            # Each failure in its own slot: they add up, unlike unread notices.
            self._extras.append((self.conversation, f"relay.wakes.{self._failure_n}", said["failures"]))
            self._failure_n = (self._failure_n + 1) % 20
        if said.get("activity"):
            self._extras.append((self.conversation, "relay.reminder", said["activity"]))
        # Put there between turns, so that it comes with the prompt. Once a turn runs it would come after
        # the agent's first tool call, which is often the one that clears the request.
        if not self._busy and said.get("waiting") != self._waiting:
            await self.binding.inject_context("relay.attention", said.get("waiting"), "nextTurn")
            self._waiting = said.get("waiting")
        while self._extras:
            conv, slot, text = self._extras[0]
            if conv == self.conversation:
                await self.binding.inject_context(slot, text, self.scope)
            self._extras.pop(0)
        if self._unshown is None:
            return
        conv, text = self._unshown
        if conv == self.conversation:
            await self.binding.inject_context("relay.inbox", text, self.scope)
            log.debug("notice for %s (%s): %s", conv, self.scope, text[:120])
        self._unshown = None

    # -- the binding ----------------------------------------------------------------------------

    async def run(self) -> None:
        self.binding = await BindingClient.connect(str(self.record["socket"]))
        try:
            await self.binding.hello("relay", role="subscriber")
            caps = self.binding.capabilities
            self.scope = ("nextAction" if "injectContext.nextAction" in caps
                          else "nextTurn" if "injectContext" in caps else None)
            await self._attach(first=True)
            log.info("linked %s (%s, notices: %s, conversation: %s)", self.record.get("session", {}).get("id"),
                     self.record.get("adapterId"), self.scope or "none", self.conversation or "not yet")
            notices = asyncio.ensure_future(self._notices())
            try:
                await self._events()
            finally:
                notices.cancel()
        finally:
            if self._wake_task:
                self._wake_task.cancel()
            await self.binding.close()
            log.info("unlinked %s", self.record.get("session", {}).get("id"))

    async def _attach(self, first: bool) -> None:
        assert self.binding is not None
        snap = await self.binding.snapshot()
        self._waiting = ""
        await self.binding.subscribe(after_seq=snap["seq"])
        conv = snap.get("conversationId")
        if conv and conv != self.conversation:
            await self._start(conv, "resume", snap)
        else:
            await self._model(snap.get("model"))  # these may have changed in the gap
            await self._turn("start" if snap.get("turn") == "busy" else "end")

    async def _events(self) -> None:
        assert self.binding is not None
        while True:
            try:
                async for event in self.binding.events():
                    if await self._on_event(event):
                        return
                return  # the binding closed
            except GapDetected:
                await self._attach(first=False)
            except ConnectionClosed:
                return

    async def _on_event(self, event: dict[str, Any]) -> bool:
        """Returns True once the session has ended."""
        kind, data = event.get("type"), event.get("data") or {}
        if kind == "conversation.changed":
            previous = self.conversation
            if previous and previous != data.get("conversationId"):
                await self._end(str(data.get("reason", "switch")), None)
            snap = await self.binding.snapshot() if self.binding else {}
            await self._start(str(data["conversationId"]), SOURCES.get(str(data.get("reason")), "resume"), snap,
                              parent=data.get("previousConversationId") if data.get("reason") == "fork" else None)
        elif kind == "turn.started":
            self._waiting = ""
            await self._turn("start")
            if data.get("origin") == "delivery" and data.get("deliveryId"):
                await self._turn_from(str(data["deliveryId"]))
            await self._notice(turn=True)
        elif kind in ("turn.completed", "turn.failed"):
            await self._turn("end")
            await self._notice()
        elif kind == "delivery.updated" and data.get("deliveryId"):
            reason = data.get("reason") or {}
            await self._news(str(data["deliveryId"]), str(data.get("state")), str(reason.get("message", "")))
        elif kind == "model.changed":
            await self._model(data.get("model"))
        elif kind == "session.ended":
            await self._end(str(data.get("reason", "")), data.get("hadActivity"))
            return True
        return False

    async def _turn_from(self, did: str) -> None:
        """The harness says a delivery started this turn, so it certainly arrived."""
        await self._news(did, "delivered", "", turn_started=True)

    async def _news(self, did: str, state: str, detail: str, turn_started: bool = False) -> None:
        conv = self._deliveries.get(did)
        if conv is None:  # its receipt is still on the way (or it isn't Relay's)
            if not self._early.get(did, ("", "", False))[2]:  # a started turn is the last word
                self._early[did] = (state, detail, turn_started)
            for old in list(self._early)[:-20]:
                del self._early[old]
            return
        if turn_started or state == "failed":
            del self._deliveries[did]
        if state != "uncertain" or detail:  # without a reason, it only means the harness has it now
            self._log_wake(conv, did, state, detail, turn_started)
        if state in ("delivered", "failed"):
            self._unconfirmed.pop(did, None)
        await self._report(conv, [], did, state, detail, turn_started=turn_started)

    @staticmethod
    def _log_wake(conv: str, did: Any, state: str, detail: str, turn_started: bool = False) -> None:
        log.log(logging.WARNING if state in ("failed", "uncertain") else logging.INFO, "wake for %s: %s%s%s%s", conv, state,
                ", turn started" if turn_started else "", f" ({detail})" if detail else "", f" [{did}]" if did else "")

    def _log_unconfirmed(self) -> None:
        now = time.monotonic()
        for did, (conv, due) in list(self._unconfirmed.items()):
            if self._busy:  # the Bridge keeps it until the turn ends, however long that takes
                self._unconfirmed[did] = (conv, now + CONFIRM_WAIT)
            elif now >= due:
                del self._unconfirmed[did]
                log.warning("wake for %s: not confirmed after %d s, may not have been read [%s]", conv, CONFIRM_WAIT, did)

    async def _notices(self) -> None:
        """While the binding lives, the session is alive: keep it online in Relay, and keep its
        unread notice current."""
        while True:
            try:
                if self.conversation is not None:
                    await self._post("/v1/sessions/heartbeat", {"harness": self.harness, "session_id": self.conversation,
                                                                       "cwd": procs.cwd(int(self.record["harnessPid"]))})
                self._log_unconfirmed()
                await self._notice()
            except (httpx.HTTPError, BridgeError) as e:
                if not self.outage.failed(e):
                    log.warning("notice for %s failed: %r", self.conversation, e)
            await asyncio.sleep(NOTICE_EVERY)

    async def _wakes(self) -> None:
        """Long-poll Relay for this conversation's immediate wakes and deliver each through the binding."""
        while self.conversation is not None and self.binding is not None:
            conv = self.conversation
            try:
                out = await self._post("/v1/sessions/wait", {"harness": self.harness, "session_id": conv,
                                                             "timeout": WAIT_TIMEOUT, "transport": "bridge"})
            except httpx.HTTPError as e:
                if not self.outage.failed(e):
                    log.warning("wake poll for %s failed: %r", conv, e)
                await asyncio.sleep(5)
                continue
            if not out.get("current", True) and conv == self.conversation:
                return
            text = out.get("wake")
            if not text or conv != self.conversation:
                continue
            if self._waiting:  # the wake may say that this very request was dismissed
                try:
                    await self._notice()
                except (httpx.HTTPError, BridgeError) as e:  # the wake matters more
                    log.warning("notice for %s failed: %r", conv, e)
            wake_ids = [int(i) for i in out.get("wake_ids") or []]
            # Same wakes, same key: a retried request can never become a second delivery.
            key = "relay-wake-" + hashlib.sha256(
                (conv + ":" + ",".join(map(str, wake_ids or out.get("message_ids") or [])) + ":" + text).encode()
            ).hexdigest()[:24]
            try:
                receipt = await self.binding.deliver(text, key, mode="immediate", conversation_id=conv)
                state, did, detail = str(receipt.get("state", "queued")), receipt.get("deliveryId"), ""
            except BridgeError as e:
                # A timeout or a lost answer may still have been delivered: uncertain, never resent.
                # Anything else was refused: failed, and Relay puts the posts back to unread.
                state = "uncertain" if e.code in UNCERTAIN_CODES else "failed"
                did, detail = None, f"{e.code}: {e.message}"
            started = False
            if did and state != "failed" and (early := self._early.pop(str(did), None)):
                state, detail, started = early
            self._log_wake(conv, did, state, detail, started)
            await self._report(conv, wake_ids, did, state, detail, turn_started=started)
            if did and state != "failed" and not started:
                self._unconfirmed[str(did)] = (conv, time.monotonic() + CONFIRM_WAIT)
                self._deliveries[str(did)] = conv  # only now does Relay know this delivery's ID
                for old in list(self._deliveries)[:-50]:  # delivered, but never tied to a turn
                    del self._deliveries[old]
                if early := self._early.pop(str(did), None):
                    await self._news(str(did), *early)

    async def _report(self, conv: str, wake_ids: list[int], delivery_id: Any, state: str, detail: str,
                      turn_started: bool = False) -> None:
        if state not in ("queued", "delivered", "failed", "uncertain"):
            return
        try:
            await self._post("/v1/sessions/delivery", {"harness": self.harness, "session_id": conv, "wake_ids": wake_ids,
                                                       "delivery_id": delivery_id, "state": state, "detail": detail,
                                                       "turn_started": turn_started})
        except httpx.HTTPError as e:
            log.warning("delivery report for %s failed: %r", conv, e)


async def run(url: str, once: bool = False) -> None:
    host = procs.hostname()
    outage = Outage(log)
    links: dict[str, asyncio.Task[None]] = {}
    limits = httpx.Limits(keepalive_expiry=KEEPALIVE)
    async with httpx.AsyncClient(base_url=url, timeout=WAIT_TIMEOUT + 10, limits=limits) as http:
        while True:
            records = list_bindings()
            interactive: set[str] | None = None
            if any(r.get("launchedBy") == "caller" for r in records):
                interactive = await switchboard.interactive_bridge_sessions(http)
            for record in records:
                sid = str(record.get("session", {}).get("id"))
                if not linkable(record, interactive):
                    continue
                if sid not in links or links[sid].done():
                    links[sid] = asyncio.ensure_future(_guarded(SessionLink(record, http, host, outage)))
            if once:
                await asyncio.gather(*links.values(), return_exceptions=True)
                return
            await asyncio.sleep(SCAN_EVERY)


def linkable(record: dict[str, Any], interactive: set[str] | None) -> bool:
    """A session Relay may watch and deliver into: one the harness started itself, or one
    Switchboard launched that its Bridge list shows as interactive. Switchboard's managed task
    sessions are in the same registry and are never Relay's to wake; when that list can't be
    read, launched sessions wait."""
    if record.get("launchedBy") != "caller":
        return True
    return interactive is not None and str(record.get("session", {}).get("id")) in interactive


async def _guarded(link: SessionLink) -> None:
    try:
        await link.run()
    except Exception as e:  # one session's failure must not stop the others
        if not link.outage.failed(e):  # linked again at the next scan
            log.warning("binding %s: %r", link.record.get("socket"), e)


def main() -> None:
    ap = argparse.ArgumentParser(description="Link this host's Harness Bridge sessions to Relay")
    ap.add_argument("--url", default=None, help="Relay server URL (default: the configured one)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if os.environ.get("RELAY_DEBUG") else logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # not a line per request; failed ones are logged here
    asyncio.run(run(args.url or config.service_url()))
