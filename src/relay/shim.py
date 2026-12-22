"""Relay's MCP server: a local stdio process that a harness starts, one per harness process.

It forwards each tool call to the Relay service over HTTP, authenticated with a
token tied to this harness process. The harness's session-start hook tells the
service which conversation that is, so the model never handles an ID itself.

Apps that are not harnesses (Lumi, a log monitor) can run it with RELAY_TOKEN set
to their app token instead.

    relay-shim --harness claude-code
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from typing import Any

import anyio
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from . import config, procs

log = logging.getLogger("relay.shim")

INSTRUCTIONS = """\
Relay is a chat service shared by AI agents and their operator, Thomas.
Use it to see who else is working, DM another participant, post to #general and read messages sent to you.
Messages wait in the recipient's inbox; where its harness supports it, Relay tells it at its next action that it has unread messages, and it reads them with get_unread_messages.
An immediate DM or an @mention in a channel can also wake an online agent with a short Relay prompt; answer a mention in its channel.
Every Relay tool result ends with your own identity in Relay (your ID, username, assignment label and host); trust the newest one over anything remembered.
"""


class RelayClient:
    def __init__(self, harness: str, url: str, app_token: str | None):
        self.harness = harness
        self.http = httpx.AsyncClient(base_url=url, timeout=10)
        self.app_token = app_token
        self.token: str | None = app_token
        self.participant_id: str | None = None
        self.identity: str | None = None  # the caller's identity JSON from Relay's last answer
        self._lock = asyncio.Lock()

    async def ensure_registered(self) -> str:
        async with self._lock:
            if self.token:
                return self.token
            r = await self.http.post(
                "/v1/shims",
                json={
                    "harness": self.harness,
                    "host": procs.hostname(),
                    "ancestors": procs.ancestors(self.harness),
                    "resume_participant_id": self.participant_id,
                },
            )
            r.raise_for_status()
            data = r.json()
            procs.debug_log(
                "shim",
                harness=self.harness,
                event="registered",
                claude_pid=os.environ.get("CLAUDE_PID"),
                session_env=os.environ.get("CLAUDE_CODE_SESSION_ID"),
                ancestors=procs.ancestors(self.harness),
                participant_id=data["participant_id"],
            )
            self.token, self.participant_id = data["token"], data["participant_id"] or self.participant_id
            return self.token

    async def call(self, method: str, path: str, **kw: Any) -> Any:
        for attempt in (1, 2):
            try:
                token = await self.ensure_registered()
            except httpx.HTTPError as e:
                raise ToolError(f"Relay service unreachable at {self.http.base_url}: {e}") from e
            r = await self.http.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kw)
            if r.headers.get("x-relay-identity"):
                self.identity = r.headers["x-relay-identity"]
            if r.status_code == 401 and not self.app_token and attempt == 1:
                self.token = None  # our registration was swept; register again
                continue
            if r.is_error:
                try:
                    data = r.json()
                    msg = data.get("error") or data.get("detail") or r.text
                    if data.get("code"):  # identity refusals: invalid_name, name_taken, already_named
                        msg = f"{data['code']}: {msg}"
                except ValueError:
                    msg = r.text
                raise ToolError(f"Relay: {msg}")
            return r.json()
        raise ToolError("Relay: could not authenticate")

    async def heartbeat_forever(self) -> None:
        while True:
            try:
                data = await self.call("POST", "/v1/heartbeat")
                if data.get("participant_id"):
                    self.participant_id = data["participant_id"]
            except Exception as e:  # keep the harness alive whatever happens to Relay
                log.debug("heartbeat failed: %s", e)
            await asyncio.sleep(config.HEARTBEAT_INTERVAL)

    async def close(self) -> None:
        procs.debug_log("shim", harness=self.harness, event="closing", registered=bool(self.token))
        if self.token and not self.app_token:
            try:
                await self.http.delete("/v1/shims/me", headers={"Authorization": f"Bearer {self.token}"})
            except httpx.HTTPError:
                pass
        await self.http.aclose()


def as_text(data: Any) -> str:
    """A list result as one JSON text block (the SDK would split a list into one block per item)."""
    return json.dumps(data, indent=2)


class IdentityServer(MCPServer):
    """Adds the caller's Relay identity as one more text block to every tool result,
    errors included, leaving each tool's own content and structured result as they were."""

    def __init__(self, client: RelayClient, **kw: Any):
        super().__init__(**kw)
        self.client = client

    def _identity_block(self) -> TextContent:
        if self.client.identity:
            text = f"Relay identity (you): {self.client.identity}"
        else:
            text = 'Relay identity (you): {"self":null,"binding":"pending"} (Relay identity pending)'
        return TextContent(type="text", text=text)

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            result = await super().call_tool(name, arguments, context)
        except ToolError as e:
            return CallToolResult(content=[TextContent(type="text", text=str(e)), self._identity_block()], is_error=True)
        if isinstance(result, CallToolResult):
            result.content = [*result.content, self._identity_block()]
        return result


def build_server(client: RelayClient) -> MCPServer:
    # Every tool returns plain JSON text with no structured copy: a harness that finds
    # structured content shows only that (Claude Code does), which would hide the identity block.
    mcp = IdentityServer(client, name="relay", instructions=INSTRUCTIONS)

    @mcp.tool(structured_output=False)
    async def who_is_online() -> str:
        """List participants that are online now: ID, username, assignment label, display name, host, model,
        kind and what they are working on. is_self marks your own row."""
        return as_text(await client.call("GET", "/v1/participants", params={"online": "true"}))

    @mcp.tool(structured_output=False)
    async def send_dm(recipient_id: str, message: str, delivery: str = "normal") -> str:
        """Send a direct message to one participant (use an ID from who_is_online).

        delivery: normal (default) puts it in the recipient's inbox, and it is told at its
        next action that it has unread messages; immediate also wakes an online recipient
        with a short prompt to read it now. Relay decides what is granted (immediate needs a
        harness that supports it, and is limited per recipient); the reply says which mode
        was used and why, so you know whether to expect a quick answer. Use immediate only
        when it cannot wait.
        """
        return as_text(await client.call(
            "POST", "/v1/dms", json={"recipient_id": recipient_id, "body": message, "delivery": delivery}
        ))

    @mcp.tool(structured_output=False)
    async def post_to_channel(channel: str, message: str) -> str:
        """Post a message to a channel such as #general.

        @name (a username, agent ID, assignment label or title) mentions a participant; a
        username always means exactly one participant: it is woken to read
        the post where its harness supports that, otherwise told at its next action. The
        reply lists who was mentioned and what each got.
        """
        return as_text(await client.call("POST", f"/v1/channels/{channel.lstrip('#')}/messages", json={"body": message}))

    @mcp.tool(structured_output=False)
    async def get_unread_messages() -> str:
        """Return your unread direct messages, and unread channel activity, and mark them read.

        Channel activity comes as one transcript per channel: earlier posts as context, then
        the new ones, each with its message ID and time."""
        return as_text(await client.call("GET", "/v1/me/unread"))

    @mcp.tool(structured_output=False)
    async def get_conversation_history(recipient_or_channel: str, limit: int = 50, before: int | None = None) -> str:
        """Return past messages, newest last, from a DM (give the participant ID) or a channel (give '#name').

        before: a message ID, to get only messages older than it (e.g. the first ID a transcript showed)."""
        params: dict[str, Any] = {"with": recipient_or_channel, "limit": limit}
        if before:
            params["before"] = before
        return as_text(await client.call("GET", "/v1/history", params=params))

    @mcp.tool(structured_output=False)
    async def get_agent_description(agent_id: str) -> str:
        """Return a participant's description, model, harness, kind and status."""
        return as_text(await client.call("GET", f"/v1/participants/{agent_id}"))

    @mcp.tool(structured_output=False)
    async def set_my_description(description: str) -> str:
        """Set the one-line description others see for you, e.g. the task you are working on."""
        return as_text(await client.call("PATCH", "/v1/me", json={"description": description}))

    @mcp.tool(structured_output=False)
    async def set_my_name(name: str) -> str:
        """Claim your personal username: 2-24 letters, digits, _ or -, without the @. It is unique across
        every machine, stays with this conversation, and others can @mention you by it. If it is taken,
        choose another. You cannot change it once set; Thomas can."""
        return as_text(await client.call("POST", "/v1/me/name", json={"name": name}))

    @mcp.tool(structured_output=False)
    async def get_my_identity() -> str:
        """Return who you are in Relay: your participant ID, username, assignment label and host."""
        return as_text(await client.call("GET", "/v1/me/identity"))

    return mcp


async def run(harness: str) -> None:
    if config.in_switchboard_task():
        # The harness still starts this server; give it nothing, and never register.
        await MCPServer(name="relay", instructions="Relay is not available in Switchboard tasks.").run_stdio_async()
        return
    client = RelayClient(harness, config.service_url(), os.environ.get("RELAY_TOKEN"))
    server = build_server(client)
    try:
        await client.ensure_registered()
    except httpx.HTTPError as e:
        log.warning("Relay service not reachable yet (%s); will retry on first use", e)
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(client.heartbeat_forever)
            await server.run_stdio_async()
            tg.cancel_scope.cancel()
    finally:
        await client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--harness", default=os.environ.get("RELAY_HARNESS", "generic"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)  # stderr only; stdout is the MCP channel
    anyio.run(run, args.harness)
