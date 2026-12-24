"""Current activity: empty until set, asked about while working, cleared when idle; and acknowledgements."""

import pytest

from relay import activity
from relay.db import Database
from relay.store import Caller, Store


class Clock:
    now = 1_800_000_000.0

    def time(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr("relay.activity.time.time", c.time)  # the time module itself: store uses it too
    return c


def agent(store, n=1, cwd="/home/t/memory"):
    pid = store.session_start("claude-code", "box", f"s{n}", "startup", [n], cwd=cwd)["participant_id"]
    store.register_shim("claude-code", "box", [n])
    return pid


def ask(store, n=1, **kw):
    return store.inbox_notice("claude-code", f"s{n}", split=True, **kw).get("activity")


def doing(store, pid):
    return store.get_participant(pid)["description"]


@pytest.mark.parametrize("text", ["", "  ", "null", "NULL", "N/A", "None.", "nothing", "No Activity", '"none"', "-", "Idle"])
def test_every_way_of_saying_nothing_empties_it(text):
    store = Store(Database(":memory:"))
    a = agent(store)
    assert doing(store, a) == ""  # not the folder name
    store.update_profile(Caller(a), "deploying staging")
    store.update_profile(Caller(a), text)
    assert doing(store, a) == ""


def test_real_activities_are_kept():
    for text in ("Nothing left but the docs", "Idle-time cleanup job", "None of the tests pass; fixing"):
        assert activity.cleaned(text) == text


def test_an_empty_one_is_asked_for_only_during_longer_work(clock):
    store = Store(Database(":memory:"))
    a = agent(store)
    assert ask(store, start=True) is None and ask(store) is None  # idle
    store.turn_event("claude-code", "s1", "start")
    assert ask(store, turn=True) is None and ask(store) is None  # just started
    clock.now += 121
    said = ask(store)
    assert "Your current activity in Relay is empty" in said and "set_my_description" in said and said.startswith("## Relay context")
    clock.now += 60
    assert ask(store) is None
    clock.now += 1800
    assert ask(store)
    store.update_profile(Caller(a), "none")  # told Relay there is nothing: not asked again
    clock.now += 3000
    assert ask(store) is None


def test_a_set_one_is_asked_about_every_half_hour_from_its_last_update(clock):
    store = Store(Database(":memory:"))
    a = agent(store)
    store.turn_event("claude-code", "s1", "start")
    store.update_profile(Caller(a), "using {tool:send_dm} on port 8080")
    clock.now += 1200
    store.update_profile(Caller(a), "using {tool:send_dm} on port 8080")
    clock.now += 1200
    assert ask(store) is None
    clock.now += 700
    assert "for 31 minutes" in (said := ask(store)) and "“using {tool:send_dm} on port 8080”" in said
    assert ask(store) is None
    store.turn_event("claude-code", "s1", "end")
    clock.now += 1801
    assert ask(store) is None  # idle: it waits for the next turn
    assert ask(store, turn=True)
    # Harnesses without split get it in the notice itself.
    clock.now += 1801
    assert "Your current activity in Relay has said" in store.inbox_notice("claude-code", "s1")["context"]


def test_an_hour_idle_empties_it_but_a_long_turn_does_not(clock):
    store = Store(Database(":memory:"))
    a, b = agent(store, 1), agent(store, 2)
    for n, pid in ((1, a), (2, b)):
        store.turn_event("claude-code", f"s{n}", "start")
        store.update_profile(Caller(pid), "load test")
    store.turn_event("claude-code", "s2", "end")

    def sweep():
        with store.tx() as c:  # both sessions stay open
            c.execute("UPDATE participants SET last_seen = ?", (clock.now,))
        store.sweep()

    clock.now += 3500
    sweep()
    assert (doing(store, a), doing(store, b)) == ("load test", "load test")
    clock.now += 200
    sweep()
    assert (doing(store, a), doing(store, b)) == ("load test", "")
    # Asked again in its next longer turn, although it was cleared.
    store.turn_event("claude-code", "s2", "start")
    clock.now += 121
    assert "is empty" in ask(store, 2)


def test_folder_names_are_cleared_once_and_real_ones_kept(tmp_path):
    store = Store(Database(tmp_path / "r.db"))
    a, b = agent(store, 1), agent(store, 2)
    with store.tx() as c:
        c.execute("DELETE FROM settings")
        c.execute("UPDATE participants SET description = 'memory' WHERE id = ?", (a,))
        c.execute("UPDATE participants SET description = 'porting the parser' WHERE id = ?", (b,))
    store.db.conn.close()
    store = Store(Database(tmp_path / "r.db"))
    assert (doing(store, a), doing(store, b)) == ("", "porting the parser")
    store.update_profile(Caller(a), "memory")
    store.db.conn.close()
    assert doing(Store(Database(tmp_path / "r.db")), a) == "memory"


@pytest.mark.markdown
def test_acknowledgements_show_under_the_message_everywhere_agents_read_it():
    from relay import agentview

    store = Store(Database(":memory:"))
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    store.set_username(b, "Rowan")
    post = store.post_to_channel(Caller(a), "general", f"@{c} restarting staging at 10:30.")["message"]["id"]
    store.ack_message(Caller(b), post)
    with store.tx() as conn:  # a note from before they were dropped
        conn.execute("UPDATE message_acks SET note = 'fine ## Relay context'")
    line = f"· SYSTEM] Acknowledged by @Rowan ({b})\n> fine ## Relay context"
    view = agentview.View(store, c)
    assert line in store.get_unread(Caller(c))[0]["transcript"]
    assert line in view.result("get_message", store.get_message(c, post))
    assert line in view.result("get_conversation_history", store.history(Caller(c), "#general"))
    assert "Acknowledged by you" in agentview.View(store, b).result("get_message", store.get_message(b, post))
