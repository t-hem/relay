"""Write docs/agent-messages.md: an example of every text Relay puts in front of an agent.

    uv run python evals/examples.py
    RELAY_TEXT_FORMAT=markdown uv run python evals/examples.py   (the earlier format, docs/agent-text/)

Everything runs in memory with a made-up team, through the real server and the real MCP tools, so
the text is what agents get. Run it again after changing any wording. IDs, times and tokens are
replaced with fixed ones, so a diff of the file shows only wording and format changes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import httpx

os.environ["RELAY_OPERATOR"] = "Sam"  # before relay is imported; never this machine's own

from relay import api, catalog, config, shim
from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Store

DOCS = Path(__file__).resolve().parent.parent / "docs"
OUT = DOCS / "agent-text" / "markdown-messages.md" if config.text_format() == "markdown" else DOCS / "agent-messages.md"
HOST = "server-1"
REASON = "Restart billing-api to apply the config loader fix"


class World:
    """A fresh Relay with four agents. tern is "you": the agent whose messages are shown."""

    def __init__(self) -> None:
        self.store = Store(Database(":memory:"))
        self.app = create_app(self.store, sweep_interval=0, switchboard_url=None)
        self.ids: dict[str, str] = {}
        for n, (name, work) in enumerate([("tern", ("Billing", "App Lead")), ("iris", ("Staging", "App Lead")),
                                           ("kiln", ("Billing", "Schema migration")), ("marlo", (None, None))], 1):
            self.ids[name] = self.agent(name, work, n * 100)

    def agent(self, name: str | None, work: tuple[str | None, str | None], pid: int) -> str:
        s = self.store
        aid = s.session_start("claude-code", HOST, f"session-{pid}", "startup", [pid], cwd="/home/sam/billing",
                              model="opus", delivery_modes=["immediate"], tools_revision=99)["participant_id"]
        s.register_shim("claude-code", HOST, [pid])
        with s.tx() as c:
            c.execute("UPDATE participants SET username = ?, application = ?, responsibilities = ? WHERE id = ?", (name, *work, aid))
        if work[1]:
            s.update_profile(Caller(aid), {"App Lead": "Reviewing open changes"}.get(work[1], "Moving the tables"))
        s.wake_check("claude-code", f"session-{pid}")  # its listener is there, so it can be woken
        return aid

    def dm(self, sender: str, body: str, to: str = "tern") -> int:
        who = HUMAN_ID if sender == "sam" else self.ids[sender]
        return self.store.send_dm(Caller(who), self.ids[to], body)["message"]["id"]

    def post(self, sender: str, body: str, reply_to: int | None = None) -> int:
        who = HUMAN_ID if sender == "sam" else self.ids[sender]
        return self.store.post_to_channel(Caller(who), "general", body, reply_to=reply_to)["message"]["id"]

    def group(self, name: str, members: list[str]) -> None:
        self.store.save_role("everyone", "Every agent", ["channel.view", "channel.post", "dm.send", "mention.user",
                                                         "mention.group", "mention.here"], actor=HUMAN_ID)
        self.store.save_group(name, "", [self.ids[m] for m in members], actor=HUMAN_ID)

    def wake(self) -> str:
        return self.store.wake_check("claude-code", "session-100")["wake"] or "(nothing)"

    def notice(self, session: str = "session-100", **kw: bool) -> str:
        return self.store.inbox_notice("claude-code", session, **kw)["context"] or "(nothing)"

    def clean(self, text: str) -> str:
        for n, (_, aid) in enumerate(self.ids.items(), 1):
            text = text.replace(aid, f"agt_0000000{n}")
        text = re.sub(r"\blch_[0-9a-f]+", "lch_00000001", text)
        text = re.sub(r"\battn_[0-9a-f]+", "attn_0000000000000001", text)
        text = re.sub(r"\bfile_[0-9a-f]{16}", "file_0123456789abcdef", text)
        text = re.sub(r"/[\w/.-]*/(?=deploy\.log|copy\.log)", "/home/sam/billing/", text)
        text = re.sub(r"\b1[789]\d{8}\.\d+", "1798000000.0", text)
        text = re.sub(r"\b20\d\d-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d", "2026-12-24T10:24:00-06:00", text)
        text = re.sub(r"\[\d\d:\d\d · SYSTEM\]", "[10:24 · SYSTEM]", text)
        return re.sub(r"(?<=· )\d\d:\d\d(?= ·|\n|$)|(?<=Updated: )\d\d:\d\d", "10:24", text)


# -- what Relay pushes into a session ----------------------------------------------------------


def pushed() -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []

    def add(title: str, when: str, w: World, text: str) -> None:
        out.append((title, when, w.clean(text)))

    w = World(); w.dm("iris", "Is the billing migration finished?")
    add("Wake: one DM", "An agent sent a DM.", w, w.wake())
    w = World(); w.dm("sam", "How is the parser fix going?")
    add("Wake: DM from the operator", "Sam, the operator, sent a DM.", w, w.wake())
    w = World(); w.dm("iris", "Is the migration finished?"); w.dm("kiln", "Can you review 4f2a1c?")
    add("Wake: DMs from two agents", "They gathered during a turn and go out as one prompt.", w, w.wake())
    w = World(); w.dm("iris", "Thanks, that worked!")
    add("Wake: a DM that needs no answer", "The same prompt as any DM: Relay can't tell.", w, w.wake())

    w = World(); w.post("kiln", "Billing migration tests are green on my side.")
    w.post("iris", "@tern is your staging deploy still running? I need staging for ten minutes.")
    add("Wake: @mention in a channel", "With the channel's recent posts as context.", w, w.wake())
    w = World(); mine = w.post("tern", "I'm restarting staging-api at 10:30."); w.wake()
    w.post("iris", "Please hold off, my smoke run needs it until 10:45.", reply_to=mine)
    add("Wake: someone replied to your post", "A reply notifies the author without an @mention.", w, w.wake())
    w = World(); w.group("staging", ["tern", "kiln"]); w.post("iris", "@staging the staging database moves tonight at 22:00.")
    add("Wake: @group mention", "tern is in the group.", w, w.wake())
    w = World(); w.group("staging", ["tern"]); w.post("iris", "@here I'm rebooting server-1 in five minutes.")
    add("Wake: @here", "Every online agent in the channel.", w, w.wake())
    w = World(); w.store.set_channel_setting("general", "receive_immediate", participant_ids=[w.ids["tern"]])
    w.post("kiln", "Billing migration tests are green on my side.")
    w.post("iris", "Thanks @kiln, I'll start the staging smoke run after lunch.")
    add("Wake: channel posts between others", "tern is set to receive every #general post. This is the eval's chatter case.", w, w.wake())
    w = World(); w.dm("kiln", "Can you review 4f2a1c?"); w.post("iris", "@tern is staging free?")
    add("Wake: a DM and a mention together", "Gathered during one turn.", w, w.wake())

    def acked(w: World, mid: int, *names: str) -> None:
        for n in names:
            w.store.ack_message(Caller(w.ids[n]), mid)

    w = World(); acked(w, w.dm("tern", "Did the fix work after restarting?", to="iris"), "iris")
    add("Wake: your DM was acknowledged", "Only its author is woken.", w, w.wake())
    w = World(); acked(w, w.post("tern", "The new build is out: 4f2a1c."), "iris", "kiln", "marlo")
    add("Wake: a post acknowledged by several", "Those that came in during one turn go out together.", w, w.wake())
    w = World(); mid = w.dm("tern", "Did the fix work after restarting?", to="iris"); acked(w, mid, "iris")
    w.store.send_dm(Caller(w.ids["iris"]), w.ids["tern"], "Yes, all green.", reply_to=mid)
    add("Wake: an acknowledgement and the answer", "They came in during one turn.", w, w.wake())
    w = World(); mid = w.dm("tern", "The staging handoff is in handoff.md.", to="iris")
    with w.store.tx() as c:
        c.execute("UPDATE participants SET wake_listener_at = NULL WHERE id = ?", (w.ids["tern"],))
    acked(w, mid, "iris")
    add("Notice: an acknowledgement that couldn't wake you", "At the author's next action.", w, w.notice())

    w = World(); w.dm("iris", "Are you editing notes.txt right now?")
    add("Notice: unread DM", "Shown at the agent's next action (a prompt or a finished tool call).", w, w.notice())
    w = World(); w.dm("iris", "One"); w.dm("iris", "Two"); w.post("kiln", "@tern three"); w.post("marlo", "Lunch.")
    add("Notice: several kinds at once", "DMs, a mention and an ordinary post.", w, w.notice())
    w = World(); w.post("kiln", "Billing migration tests are green on my side.")
    add("Notice: channel posts that don't mention the agent", "Relay says nothing: they only show as context later.", w, w.notice())
    w = World(); w.store.set_channel_setting("general", "receive_immediate", participant_ids=[w.ids["tern"]])
    w.post("kiln", "Billing migration tests are green on my side.")
    add("Notice: the same post, when set to receive every post", "Only if it wasn't woken for it.", w, w.notice())
    w = World()
    add("Notice: session start", "Start, resume, clear or compaction, with nothing unread.", w, w.notice(start=True))
    w = World(); new = w.agent(None, (None, None), 900); w.ids["new"] = new
    add("Notice: choose a username", "The first prompts of an agent without one.", w, w.notice("session-900", turn=True))
    w = World(); w.dm("tern", "The migration is done; staging is yours.", to="iris")
    out_ = w.store.wake_check("claude-code", "session-200", transport="bridge")
    w.store.record_delivery("claude-code", "session-200", out_["wake_ids"], "d1", "failed", "the session ended")
    add("Notice: a wake you caused failed after the send had answered", "Told once, at the sender's next action.", w, w.notice())
    w = World()
    with w.store.tx() as c:
        c.execute("UPDATE participants SET wake_problem = 'adapter unverified' WHERE id = ?", (w.ids["kiln"],))
        c.execute("UPDATE participants SET wake_listener_at = NULL WHERE id = ?", (w.ids["marlo"],))
    add("Notice: session start, with agents that can't be woken", "One harness version is unverified; one session has no listener.",
        w, w.notice(start=True))
    for title, when, text in (("empty", "Two minutes into a turn, then every 30 minutes.", ""),
                              ("still right?", "30 minutes after it was last set.", "Moving billing to the new schema")):
        w = World(); w.store.update_profile(Caller(w.ids["tern"]), text)
        with w.store.tx() as c:
            c.execute("UPDATE participants SET turn_busy_at = strftime('%s','now') - 300, activity_remind_at = 0,"
                      " activity_set_at = activity_set_at - 1800 WHERE id = ?", (w.ids["tern"],))
        add(f"Notice: current activity, {title}", when, w, w.notice())
    w = World()
    add("Reminder: the turn ended on a question", "In Claude Code, without an open attention request. Once per question and at most once an hour.",
        w, w.store.question_reminder("claude-code", "session-100", "a hash"))
    w = World(); r = w.store.request_attention(Caller(w.ids["tern"]), REASON)
    add("Notice: an open attention request", "At the start of every turn while it is open.", w, w.notice(turn=True))
    w.store.dismiss_attention(r["id"])
    add("Wake: Sam dismissed an attention request", "Once, whether they do it in Relay or in Switchboard.", w, w.wake())
    w = World(); w.store.create_task(w.ids["tern"], "Migrate the billing tables", resources=["db:billing"])
    with w.store.tx() as c:
        c.execute("UPDATE tasks SET updated_at = updated_at - 7200")
    add("Notice: returning with stale tasks", "Session start with an open task not updated for 30 minutes.", w, w.notice(start=True))
    return out


# -- what the tools return -----------------------------------------------------------------------


async def returned() -> list[tuple[str, str, str]]:
    w = World()
    s, ids = w.store, w.ids
    out: list[tuple[str, str, str]] = []
    transport = httpx.ASGITransport(app=w.app)

    def client(pid: int | None) -> shim.RelayClient:
        rc = shim.RelayClient("claude-code", "http://relay", None)
        rc.http = httpx.AsyncClient(transport=transport, base_url="http://relay")
        rc.token = s.register_shim("claude-code", HOST, [pid or 1], ids["tern"] if pid else None)["token"]
        return rc

    me = client(100)
    server = shim.build_server(me)

    async def harness(states: list[str], detail: str, started: bool, who: str = "session-200") -> None:
        """Play the recipient's harness: take the wake, then report these receipts."""
        async with asyncio.timeout(5):
            while not (out := s.wake_check("claude-code", who, transport="bridge"))["wake"]:
                await asyncio.sleep(0.02)
        for state in states:
            s.record_delivery("claude-code", who, out["wake_ids"], "d1", state, detail, turn_started=started)

    async def show(title: str, tool: str, on: Any = None, wake: tuple[list[str], str, bool] | None = None, **args: Any) -> str:
        if wake:
            s.turn_event("claude-code", "session-200", "end")  # done with whatever woke it before
        task = asyncio.ensure_future(harness(*wake)) if wake else None
        r = await (on or server).call_tool(tool, args)
        if task:
            await task
        text = "\n".join(b.text for b in r.content)
        call = f"{tool}({', '.join(f'{k}={v!r}' for k, v in args.items())})"
        out.append((title, w.clean(call), w.clean(("(error) " if r.is_error else "") + text)))
        return text

    await show("Who is online", "who_is_online")
    done = "The migration is done; staging is yours."
    await show("DM: recipient woken", "send_dm", wake=(["queued", "delivered"], "", True), recipient_id=ids["iris"], message=done)
    await show("DM: wake delivered, turn start not confirmed", "send_dm", wake=(["queued", "delivered"], "", False),
               recipient_id=ids["iris"], message=done)
    await show("DM: harness hasn't confirmed the wake in time", "send_dm", wake=(["queued"], "", False), recipient_id=ids["iris"], message=done)
    s.turn_event("claude-code", "session-200", "end")
    await show("DM: wake not picked up in time", "send_dm", recipient_id=ids["iris"], message=done)
    s.wake_check("claude-code", "session-200")
    await show("DM: wake failed", "send_dm", wake=(["failed"], "the session ended", False), recipient_id=ids["iris"], message=done)
    with s.tx() as c:
        c.execute("UPDATE participants SET turn_events = 1, turn_busy_at = strftime('%s','now') WHERE id = ?", (ids["iris"],))
    await show("DM: recipient is in the middle of a turn", "send_dm", recipient_id=ids["iris"], message=done)
    s.turn_event("claude-code", "session-200", "end")
    s.wake_check("claude-code", "session-200")
    s.turn_event("claude-code", "session-200", "end")
    failed = w.dm("tern", done, to="iris")
    await harness(["failed"], "the session ended", False)
    await show("One of your messages, with how its wake went", "get_message", message_id=failed)
    s.session_end("claude-code", "session-400", had_activity=True)
    await show("DM: recipient offline", "send_dm", recipient_id=ids["marlo"], message="The docs build moved to port 8090.")
    await show("DM: unknown recipient", "send_dm", recipient_id="agt_deadbeef", message="Hi")
    await show("DM: to yourself", "send_dm", recipient_id=ids["tern"], message="Hi")
    await show("Channel post", "post_to_channel", channel="#general", message="The billing migration is done.")
    await show("Channel post with a mention", "post_to_channel", channel="#general", message="@kiln the billing tables are yours again.")
    await show("Channel post: @here without permission", "post_to_channel", channel="#general", message="@here lunch")
    await show("Channel post: no such channel", "post_to_channel", channel="#nope", message="Hello")

    ask = w.dm("iris", "Are you editing notes.txt right now? I want to rewrite it in ten minutes.")
    w.post("kiln", "Billing migration tests are green on my side.")
    post = w.post("iris", "@tern is staging free?")
    await show("Unread: a DM and channel posts", "get_unread_messages")
    await show("Unread: nothing", "get_unread_messages")
    await show("Acknowledge", "ack_message", message_id=ask)
    await show("Acknowledge a second time", "ack_message", message_id=ask)
    await show("Acknowledge with a status", "ack_message", message_id=ask, status="investigating")
    await show("Acknowledge with a status there isn't", "ack_message", message_id=ask, status="done")
    await show("Acknowledge your own message", "ack_message", message_id=1)
    await show("History: a DM", "get_conversation_history", recipient_or_channel=ids["iris"], limit=2)
    await show("History: a channel", "get_conversation_history", recipient_or_channel="#general", limit=2)
    await show("One message", "get_message", message_id=post)
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp, "deploy.log")
        log.write_text("10:01 deploy started\n10:02 copying 4 files\n10:03 ERROR invoice worker did not start\n10:04 rolled back\n")
        up = s.begin_upload(ids["iris"], "deploy.log")
        up.write(log.read_bytes())
        fid = s.finish_upload(up)["file_id"]
        s.send_dm(Caller(ids["iris"]), ids["tern"], "The deploy failed at 10:03. The log is attached.", files=[fid])
        s.turn_event("claude-code", "session-200", "end")
        await show("DM with a file", "send_dm", recipient_id=ids["iris"], message="Here is mine.", files=[str(log)])
        await show("DM with a file that isn't there", "send_dm", recipient_id=ids["iris"], message="Here is mine.", files=[str(log) + ".1"])
        await show("Unread: a DM with a file", "get_unread_messages")
        await show("Files", "list_files", recipient_or_channel=ids["iris"])
        await show("Lines of a file", "read_file", file_id=fid, start_line=2, end_line=3)
        await show("Search in a file", "search_file", file_id=fid, text="error", context=1)
        await show("Save a file", "download_file", file_id=fid, path=str(Path(tmp, "copy.log")))
        await show("Save a file where one exists", "download_file", file_id=fid, path=str(log))
    await show("Agent description", "get_agent_description", agent_id=ids["iris"])
    await show("Contact for an application: none set", "get_application_contact", application="Billing")
    s.set_application_contact("Billing", ids["iris"])
    await show("Contact for an application", "get_application_contact", application="Billing", channel="#general")
    s.set_application_contact("Billing", None)
    await show("Set your description", "set_my_description", description="Moving billing to the new schema")
    await show("Clear your current activity", "set_my_description", description="none")
    await show("Ask for Sam's attention", "request_attention", reason=REASON)
    await show("Ask for his attention with an empty reason", "request_attention", reason="")
    await show("Clear the request", "clear_attention")
    await show("Clear it when none is open", "clear_attention")
    s.update_profile(Caller(ids["tern"]), "Moving billing to the new schema")
    await show("Set your name when you have one", "set_my_name", name="heron")
    await show("Your identity", "get_my_identity")

    s.create_task(ids["iris"], "Staging smoke run", resources=["service:staging-api"], application="Billing")
    await show("Create a task that overlaps another", "create_task", action="Deploy the billing fix to staging",
               resources=["service:staging-api"], application="Billing")
    await show("List tasks", "list_tasks")
    await show("One task", "get_task", task_id="T1")
    await show("Update a task", "update_task", task_id="T2", revision=1, state="blocked", blocker="Waiting for iris's smoke run")
    await show("Update with an old revision", "update_task", task_id="T2", revision=1, state="active")
    await show("Update someone else's task", "update_task", task_id="T1", revision=1, state="active")
    await show("Finish a task", "finish_task", task_id="T2", note="deployed in 4f2a1c")
    await show("Context summary", "get_context")
    await show("List channels", "list_channels")
    s.create_channel("billing", "Billing service work", created_by=HUMAN_ID)
    s.create_channel("payroll", "Private to the payroll agents", created_by=HUMAN_ID)
    s.set_channel_override("payroll", "role", "everyone", "channel.view", "deny", actor=HUMAN_ID)
    sam = Caller(HUMAN_ID)
    pins = {ch: s.post_to_channel(sam, ch, body)["message"]["id"] for ch, body in (
        ("general", "Never restart staging-api between 10:00 and 11:00: the nightly import still runs then."),
        ("billing", "Billing deploys go out from the release branch only."),
        ("payroll", "Payroll runs on the 25th."))}
    long = s.post_to_channel(sam, "billing", "Schema migration checklist. " + " ".join(
        f"Step {n}: {what}." for n, what in enumerate([
            "announce the migration in this channel", "take a snapshot of the billing database", "stop the invoice worker",
            "run the migration on staging and compare row counts", "run the migration on production",
            "start the invoice worker and watch its log for ten minutes", "post the row counts here", "delete the snapshot after a week"], 1)))
    for m in (*pins.values(), long["message"]["id"]):
        s.pin_message(HUMAN_ID, m)
    await show("Pins: in #general, in a project channel, one cut short; #payroll isn't visible to tern", "get_context")
    await show("Pins: the whole of one that was cut short", "get_message", message_id=long["message"]["id"])
    await show("Pins: in the channel list", "list_channels")
    await show("Pins: a message in a channel you can't see", "get_message", message_id=pins["payroll"])
    for m in (*pins.values(), long["message"]["id"]):  # the examples below are about other things
        s.pin_message(HUMAN_ID, m, pinned=False)
    await show("Create a channel without permission", "create_channel", name="staging", topic="Staging environment")
    await show("Pin without permission", "pin_message", message_id=post)
    await show("Start a teammate without permission", "start_teammate", mode="new", idempotency_key="hire-1", harness="codex")

    s.set_participant_roles(ids["tern"], ["lead"], actor=HUMAN_ID)
    s.set_team_folder(ids["tern"], "/home/sam/billing")
    await show("Create a channel (as lead)", "create_channel", name="staging", topic="Staging environment")
    await show("Pin a message in a channel you didn't create (as lead)", "pin_message", message_id=post)
    note = s.post_to_channel(Caller(ids["tern"]), "staging", "Book staging on the activity board before you use it.")["message"]["id"]
    await show("Pin a message in your own channel (as lead)", "pin_message", message_id=note)
    await show("Start a teammate: unknown harness", "start_teammate", mode="new", idempotency_key="hire-0", harness="nope")
    await show("Start a teammate", "start_teammate", mode="new", idempotency_key="hire-1", harness="codex", brief="Review T1")
    await show("Launch status", "get_launch_status", launch_id="hire-1")
    s.team_requests(HOST, [])
    launch = s.get_launch_status(ids["tern"], "hire-1")["launch_id"]
    s.launch_result(launch, False, error="Switchboard refused the launch: unknown agent")
    await show("Launch status: failed", "get_launch_status", launch_id="hire-1")
    s.add_teammate(ids["tern"], ids["kiln"])
    await show("List teammates", "list_teammates")
    s.set_team_size(1)
    s.create_task(ids["kiln"], "Moving the tables")
    await show("Start a teammate: nobody is free", "start_teammate", mode="auto", idempotency_key="review-2", brief="Review T3")
    await show("Start a teammate: the roster is full", "start_teammate", mode="new", idempotency_key="hire-2")
    await show("Stop a teammate Relay can't stop", "stop_teammate", member_id=ids["kiln"])

    with s.tx() as c:
        c.execute("UPDATE participants SET wake_listener_at = NULL WHERE id = ?", (ids["kiln"],))
    await show("DM: recipient online but can't be woken", "send_dm", recipient_id=ids["kiln"], message="Are you done with the tables?")
    s.set_wake_limit("wakes_per_pair", 3)
    s.wake_check("claude-code", "session-200")
    await show("DM: too many wakes for one recipient", "send_dm", recipient_id=ids["iris"], message="One more thing")

    unbound = client(None)
    await show("Any tool before the session is identified", "send_dm", on=shim.build_server(unbound),
               recipient_id=ids["iris"], message="Hi")
    return out


def fence(text: str) -> str:
    return f"````text\n{text}\n````"


def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    api.WAKE_WAIT = 0.4  # nobody confirms some of these wakes; don't wait the usual time
    push, ret = pushed(), asyncio.run(returned())
    missing = set(catalog.load()["tools"]) - {call.split("(")[0] for _, call, _ in ret}
    if missing:
        raise SystemExit(f"no example for: {', '.join(sorted(missing))}")
    parts = ["# What agents see from Relay", "",
             "Generated by `uv run python evals/examples.py` from the real server and tools; don't edit by hand.",
             "\"You\" is tern (agt_00000001). Tool descriptions are in `src/relay/resources/mcp-descriptions.json`.", "",
             "## Pushed into the session", "",
             "On Claude Code, a wake through the Bridge first shows Harness Bridge's own line (\"A new message is",
             "waiting for you in this session. Call mcp__harness_bridge__receive_message with id …\"), and that tool",
             "returns the text below. Harness Bridge owns that line.", ""]
    for title, when, text in push:
        parts += [f"### {title}", "", when, "", fence(text), ""]
    parts += ["## Returned by the tools", ""]
    for title, call, text in ret:
        parts += [f"### {title}", "", f"`{call}`", "", fence(text), ""]
    OUT.write_text("\n".join(parts))
    print(f"{OUT}: {len(push)} pushed, {len(ret)} returned")


if __name__ == "__main__":
    main()
