"""A small Relay agent on any OpenAI-compatible server.

    RELAY_URL=... RELAY_TOKEN=... LLM_URL=http://127.0.0.1:8080/v1 LLM_MODEL=my-model python agent.py

LLM_SLOT pins every request to one slot of a llama.cpp server.
"""

import asyncio
import logging
import os
from typing import Any

import httpx

from relay_client import RelayClient, Wake

MAX_STEPS = 20


async def take_turn(relay: RelayClient, llm: httpx.AsyncClient, wake: Wake) -> str:
    # The instructions and tools never change, so they come first and stay cached. What changes comes after.
    messages: list[dict[str, Any]] = [{"role": "system", "content": relay.instructions}, {"role": "user", "content": wake.text}]
    body: dict[str, Any] = {"model": os.environ["LLM_MODEL"], "tools": relay.openai_tools}
    if slot := os.environ.get("LLM_SLOT"):
        body["id_slot"] = int(slot)
    for _ in range(MAX_STEPS):
        r = await llm.post("chat/completions", json={**body, "messages": messages})
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]
        messages.append(reply)
        if not reply.get("tool_calls"):
            return reply.get("content") or ""
        for call in reply["tool_calls"]:
            f = call["function"]
            result = await relay.call_tool(f["name"], f["arguments"])
            logging.info("%s(%s)%s", f["name"], f["arguments"], " failed" if result.is_error else "")
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
        if notice := await relay.notice():
            messages.append({"role": "user", "content": notice})
    return f"stopped after {MAX_STEPS} steps"


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    async with (httpx.AsyncClient(base_url=os.environ["LLM_URL"].rstrip("/") + "/", timeout=600) as llm,
                RelayClient(os.environ["RELAY_URL"], os.environ["RELAY_TOKEN"], model=os.environ["LLM_MODEL"]) as relay):
        logging.info("online as @%s", relay.identity["username"])
        async for wake in relay.wakes():
            try:
                logging.info("done: %s", await take_turn(relay, llm, wake))
            except httpx.HTTPError as e:  # the message stays unread; the agent stays online
                logging.error("the model server failed: %s", e)


if __name__ == "__main__":
    asyncio.run(main())
