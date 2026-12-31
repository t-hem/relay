"""Application contacts: who a report about a whole application is for, and who then isn't woken."""

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, NotFound, RelayError, Store
from test_agentjson import blocks


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n, name=None, app=None):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    if name:
        store.set_my_name(Caller(pid), name)
    if app:
        store.set_profile(pid, application=app)
    store.wake_check("claude-code", f"s{n}")
    return pid


def woken(store, *ns):
    return [n for n in ns if store.wake_check("claude-code", f"s{n}")["wake"]]


def report(store, sender, app, fallback, text="All quiet.", channel="#reports"):
    """What the report bot does with a daily report."""
    who = store.application_contact(app, channel)
    tags = {"set": [who["mention"]], "not_set": fallback, "unavailable": []}[who["state"]]
    return store.post_to_channel(Caller(sender), channel, " ".join([*tags, f"{app} daily log report\n\n{text}"]))["message"]


def test_reports_wake_only_the_contact_and_everyone_allowed_can_read_them(store):
    architect = agent(store, 1, "architect", "Atlas")
    leads = [agent(store, n, f"lead{n}", "Atlas") for n in range(2, 7)]
    other, bot = agent(store, 7, "ledger", "Ledger"), agent(store, 8, "bot")
    store.create_channel("reports", created_by=HUMAN_ID)
    names = [f"@lead{n}" for n in range(2, 7)]
    everyone = range(1, 9)

    before = report(store, bot, "Atlas", names)  # not configured: as it was
    assert {m["participant_id"] for m in before["mentions"]} == set(leads) and woken(store, *everyone) == [2, 3, 4, 5, 6]

    store.set_application_contact("Atlas", architect)
    healthy = report(store, bot, "atlas", names)
    assert [m["participant_id"] for m in healthy["mentions"]] == [architect] and woken(store, *everyone) == [1]
    unrelated = report(store, bot, "Ledger", ["@ledger"])
    assert [m["participant_id"] for m in unrelated["mentions"]] == [other] and woken(store, *everyone) == [7]
    noisy = report(store, bot, "Atlas", names, "```\nERROR @lead2 @here failed\n```\n> @lead3 said \\@lead4\nSee `@lead5`.")
    assert [m["participant_id"] for m in noisy["mentions"]] == [architect] and woken(store, *everyone) == [1]
    for pid in leads:
        assert {healthy["id"], noisy["id"]} <= {m["id"] for m in store.history(Caller(pid), "#reports")}

    passed_on = store.post_to_channel(Caller(architect), "#reports", f"@lead2 @lead4 please look at message {noisy['id']}")["message"]
    assert {m["participant_id"] for m in passed_on["mentions"]} == {leads[0], leads[2]} and woken(store, *everyone) == [2, 4]
    assert store.send_dm(Caller(bot), leads[1], "just you")["message"] and woken(store, *everyone) == [3]


def test_the_contact_survives_a_rename_and_says_what_is_wrong(store):
    a, b = agent(store, 1, "ash", "Atlas"), agent(store, 2, "birch")
    hidden = store.create_channel("hidden", created_by=HUMAN_ID)
    assert store.application_contact("Atlas")["state"] == "not_set"
    store.set_application_contact("Atlas", a)
    store.set_username(a, "aspen")
    assert store.application_contact(" ATLAS ")["mention"] == "@aspen"
    store.session_end("claude-code", "s1", had_activity=True)
    assert (store.application_contact("Atlas")["state"], store.application_contact("Atlas")["online"]) == ("set", False)
    store.set_channel_override(hidden["id"], "participant", a, "channel.view", "deny", actor=HUMAN_ID)
    out = store.application_contact("Atlas", "#hidden")
    assert out["state"] == "unavailable" and "#hidden" in out["problem"]
    assert store.application_contact("Atlas", "#general")["state"] == "set"
    with pytest.raises(NotFound):
        store.application_contact("Atlas", "#nowhere")
    store.set_channel_override(hidden["id"], "participant", b, "channel.view", "deny", actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.application_contact("Atlas", "#hidden", viewer=b)
    store.delete_participants([a])
    assert store.application_contact("Atlas")["problem"] == "that agent was deleted"
    assert store.set_application_contact("Atlas", None)["state"] == "not_set"
    for bad in ("sam", "agt_nobody"):
        with pytest.raises(RelayError):
            store.set_application_contact("Atlas", bad)


def test_the_settings_page_and_the_tool(store):
    a, b = agent(store, 1, "ash", "Atlas"), agent(store, 2, "birch")
    token = store._one("SELECT token FROM shims WHERE participant_id = ?", (b,))["token"]
    http = TestClient(create_app(store, switchboard_url=None))
    assert http.put("/ui/application-contacts/Atlas", json={"participant_id": a}).json()["state"] == "set"
    http.put("/ui/application-contacts/Web%2FAI", json={"participant_id": b})
    assert [(x["application"], x["participant_id"]) for x in http.get("/ui/application-contacts").json()] == [("Atlas", a), ("Web/AI", b)]
    r = http.get("/v1/application-contact", params={"application": "Atlas"}, headers={
        "Authorization": f"Bearer {token}", "X-Relay-Tool": "get_application_contact", "X-Relay-Structured": "1"})
    assert blocks(r.json())[-1]["contact"]["username"] == "ash" and '"mention": "@ash"' in r.headers["x-relay-result"]
    context = store.context_packet(a)
    assert blocks(context)[0]["profile"]["contact_for"] == ["Atlas"] and "You are the contact for Atlas." in context
    assert [x for x in blocks(store.context_packet(b)) if "online_agents" in x][0]["online_agents"][1]["contact_for"] == ["Atlas"]


@pytest.mark.markdown
def test_markdown(store):
    a, b = agent(store, 1, "ash", "Atlas"), agent(store, 2, "birch")
    store.set_application_contact("Atlas", a)
    assert "\nContact for: Atlas\n" in store.context_packet(a) and "(contact for Atlas)" in store.context_packet(b)
    from relay import agentview

    said = agentview.view(store, b)._get_application_contact(store.application_contact("Atlas"))
    assert "Contact: @ash" in said and "@ash is the one to turn to" in said
