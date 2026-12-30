"""The Markdown agent text shows times in the zone from Relay's settings, not in the server machine's."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from relay import agentview
from relay.db import Database
from relay.store import Caller, Store

AT = datetime(2026, 1, 5, 22, 30, tzinfo=ZoneInfo("UTC")).timestamp()


@pytest.mark.parametrize("zone, shown", [("Asia/Tokyo", "Jan 06 07:30"), ("America/Chicago", "Jan 05 16:30")])
def test_a_time_is_shown_in_the_zone_it_is_given(zone, shown):
    assert agentview.clock(AT, ZoneInfo(zone)) == shown


def test_the_date_is_left_out_when_it_is_today_in_that_zone():
    now = datetime.now(ZoneInfo("Asia/Tokyo"))
    assert agentview.clock(now.timestamp(), now.tzinfo) == now.strftime("%H:%M")


@pytest.mark.markdown
@pytest.mark.parametrize("zone, posted, acked", [("Asia/Tokyo", "Jan 06 07:30", "Jan 06 07:31"), ("America/Chicago", "Jan 05 16:30", "Jan 05 16:31")])
def test_channel_history_wakes_and_statuses_use_the_zone_from_settings(zone, posted, acked):
    store = Store(Database(":memory:"))
    store.set_timezone(zone)
    a, b = [store.session_start("claude-code", "h", f"s{n}", "startup", [n], cwd="/x")["participant_id"] for n in (1, 2)]
    for n in (1, 2):
        store.register_shim("claude-code", "h", [n])
    mid = store.post_to_channel(Caller(a), "general", f"@{b} look")["message"]["id"]
    store.ack_message(Caller(b), mid)
    with store.tx() as c:
        c.execute("UPDATE messages SET created_at = ?", (AT,))
        c.execute("UPDATE message_acks SET at = ?", (AT + 60,))
        cid = c.execute("SELECT conversation_id FROM messages WHERE id = ?", (mid,)).fetchone()[0]
        me = c.execute("SELECT * FROM participants WHERE id = ?", (b,)).fetchone()
        transcript = store._channel_transcript(c, me, cid, mid)
    seen = agentview.view(store, b).result("get_message", store.get_message(b, mid))
    for text in (transcript, seen):
        assert f"{mid} · {posted}" in text and f"[{acked} · SYSTEM]" in text
