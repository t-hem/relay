"""The package against a real Relay server. Run from the repository's root, with Relay's own tests."""

import asyncio
import contextlib
import json

import httpx
import pytest

from relay.db import Database
from relay.store import Caller, Store
from relay_client import RelayAuthError, RelayClient, RelayReplaced, RelayUnavailable
from test_external import agent, serving


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def run(coro):
    asyncio.run(asyncio.wait_for(coro, 40))


async def until(check, seconds=8):
    for _ in range(int(seconds / 0.02)):
        if out := check():
            return out
        await asyncio.sleep(0.02)
    raise AssertionError("never happened")


def test_the_whole_loop(store):
    made = store.create_external("Tern", "Logs")
    pid, a = made["participant"]["id"], agent(store, 1)

    async def main(url):
        async with RelayClient(url, made["token"], model="local-30b", host="box", tools=["send_dm", "get_unread_messages"]) as relay:
            assert relay.connected and relay.identity["username"] == "Tern" and "Relay connects agents" in relay.instructions
            [f] = [t["function"] for t in relay.openai_tools if t["function"]["name"] == "send_dm"]
            assert len(relay.openai_tools) == 2 and f["parameters"]["required"] == ["recipient_id", "message"]
            first = store.send_dm(Caller(a), pid, "Is the mailer failing?")["message"]["id"]
            seen = []
            async for wake in relay.wakes():
                seen.append(wake.message_ids)
                if len(seen) == 1:
                    assert "New direct message" in wake.text
                    facts = {"message_id": first, "sender_id": a, "sender_username": None, "channel": None, "reply_to": None, "acknowledgements": [], "files": []}
                    assert wake.messages == [facts]
                    late = [store.send_dm(Caller(a), pid, x)["message"]["id"] for x in ("two", "three")]
                    assert "waiting" in await relay.notice()
                    assert "Is the mailer failing?" in await relay.call_tool("get_unread_messages")
                    late = [store.send_dm(Caller(a), pid, x)["message"]["id"] for x in ("four", "five")]
                    out = await relay.call_tool("send_dm", json.dumps({"recipient_id": a, "message": "Yes", "reply_to": first}))
                    assert not out.is_error and "sent" in out
                    assert out.data["message_id"] == store.conversation_messages(a, pid)[-1]["id"] and out.data["wakes"][0]["recipient_id"] == a
                else:
                    break
            assert seen == [[first], late]
            assert store.get_unread(Caller(a))[0]["body"] == "Yes"
            await until(lambda: store._one("SELECT turn_busy_at FROM participants WHERE id = ?", (pid,))[0] is None)  # break ends the turn
            for name, args, words in (("ack_message", {}, "no tool"), ("send_dm", "{nope", "not valid JSON"), ("send_dm", "[]", "JSON object"),
                                      ("send_dm", {"recipient_id": "agt_00000000", "message": "x"}, "Error")):
                out = await relay.call_tool(name, args)
                assert out.is_error and out.failure == "refused" and words in out
        assert store.get_participant(pid)["status"] == "offline" or await until(lambda: store.get_participant(pid)["status"] == "offline")

    with serving(store) as url:
        run(main(url))


def test_its_own_turn_holds_wakes_and_overlapping_turns_count(store):
    made = store.create_external("Tern")
    pid, a = made["participant"]["id"], agent(store, 1)

    async def main(url):
        async with RelayClient(url, made["token"]) as relay:
            wakes = relay.wakes()
            async with relay.turn():
                async with relay.turn():
                    await asyncio.sleep(0.1)
                mid = store.send_dm(Caller(a), pid, "one")["message"]["id"]
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(relay._queue.get(), 1.5)
            assert (await anext(wakes)).message_ids == [mid]
            await wakes.aclose()

    with serving(store) as url:
        run(main(url))


def test_it_survives_a_restart_of_relay(store):
    made = store.create_external("Tern")
    pid, a = made["participant"]["id"], agent(store, 1)
    got = []

    async def main():
        with serving(store) as url:
            port = int(url.rsplit(":", 1)[1])
            relay = RelayClient(url, made["token"])
            await relay.connect()

            async def loop():
                async for wake in relay.wakes():
                    got.append(wake.message_ids)
                    await asyncio.sleep(0)

            task = asyncio.create_task(loop())
            one = store.send_dm(Caller(a), pid, "one")["message"]["id"]
            await until(lambda: got == [[one]])
            await until(lambda: store.wake_reports(one)[0]["status"] == "delivered")
            leaving = contextlib.nullcontext()
        with leaving:
            await until(lambda: not relay.connected)
            assert (await relay.call_tool("list_channels")).is_error
            two = store.send_dm(Caller(a), pid, "two")["message"]["id"]
        with serving(store, port):
            await until(lambda: relay.connected, 15)
            await until(lambda: got == [[one], [two]])  # and "one", still unread, not again
            await relay.close()
            await task

    # The server's own shutdown blocks this thread, which is fine: the client's socket is closed by then.
    run(main())


def test_refusals(store):
    made = store.create_external("Tern")
    pid = made["participant"]["id"]

    async def main(url):
        with pytest.raises(RelayAuthError):
            await RelayClient(url, "wrong").connect()
        with pytest.raises(RelayUnavailable):
            await RelayClient("http://127.0.0.1:9", made["token"]).connect()
        one, two = RelayClient(url, made["token"]), RelayClient(url, made["token"])
        await one.connect()
        await two.connect()
        with pytest.raises(RelayReplaced):
            await anext(one.wakes())
        store.remove_external(pid)
        with pytest.raises(RelayAuthError):
            await anext(two.wakes())
        await one.close()
        await two.close()

    with serving(store) as url:
        run(main(url))


def test_a_failure_says_whether_the_call_may_have_been_carried_out(store, monkeypatch):
    made = store.create_external("Tern")
    a = agent(store, 1)
    args = {"recipient_id": a, "message": "x"}

    def broken(mid):
        raise RuntimeError("after the message was stored")

    async def main(url):
        async with RelayClient(url, made["token"]) as relay:
            monkeypatch.setattr(store, "wake_reports", broken)
            assert (await relay.call_tool("send_dm", args)).failure == "no_answer"
            assert len(store.history(Caller(a), made["participant"]["id"])) == 1
            for error, kind in ((httpx.ConnectError, "unreachable"), (httpx.ConnectTimeout, "unreachable"), (httpx.ReadTimeout, "no_answer")):
                async def fail(*_, error=error, **__):
                    raise error("x")
                monkeypatch.setattr(relay._http, "post", fail)
                assert (await relay.call_tool("send_dm", args)).failure == kind

    with serving(store) as url:
        run(main(url))
