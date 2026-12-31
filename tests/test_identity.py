import json
import os
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

from relay import catalog
from relay.api import create_app
from relay.db import Database
from relay.identity import MAX_NAME_PROMPTS, IdentityError
from relay.store import Caller, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, conv, host="server-1", harness="codex", tools_revision=2):
    return store.session_start(harness, host, conv, "startup", [900], cwd="/x",
                               tools_revision=tools_revision)["participant_id"]


def me(pid):
    return Caller(participant_id=pid)


def code(fn):
    with pytest.raises(IdentityError) as e:
        fn()
    return e.value.code


def test_a_handle_is_unique_across_hosts_case_and_archive(store):
    ash = agent(store, "c1", "server-1")
    rowan = agent(store, "c2", "server-2")
    iris = agent(store, "c3", "laptop-1")
    assert store.set_my_name(me(ash), " Ash ")["username"] == "Ash"
    assert code(lambda: store.set_my_name(me(rowan), "ash")) == "name_taken"
    store.session_end("codex", "c1", had_activity=True)
    with store.tx() as c:
        c.execute("UPDATE participants SET archived_at = 1 WHERE id = ?", (ash,))
    assert code(lambda: store.set_my_name(me(iris), "ASH")) == "name_taken"
    # Same owner, same name (any case): fine, stored spelling returned.
    with store.tx() as c:
        c.execute("UPDATE participants SET archived_at = NULL WHERE id = ?", (ash,))
    assert store.set_my_name(me(ash), "ASH")["username"] == "Ash"
    assert code(lambda: store.set_my_name(me(ash), "Ember")) == "already_named"


def test_concurrent_claims_have_one_winner(tmp_path):
    db = tmp_path / "r.db"
    store = Store(Database(str(db)))
    pids = [agent(store, f"c{i}", f"host{i}") for i in range(8)]
    results = []

    def claim(pid, name):
        s = Store(Database(str(db)))
        try:
            s.set_my_name(me(pid), name)
            results.append("ok")
        except IdentityError as e:
            results.append(e.code)

    threads = [threading.Thread(target=claim, args=(p, ("Ash", "ash", "ASH", "aSh")[i % 4])) for i, p in enumerate(pids)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 1 and results.count("name_taken") == 7


@pytest.mark.parametrize("name", ["a", "x" * 25, "has space", "@Ash", "émile", "", None, 7])
def test_invalid_names(store, name):
    assert code(lambda: store.set_my_name(me(agent(store, "c1")), name)) == "invalid_name"


@pytest.mark.parametrize("name", ["sam", "Relay", "everyone", "agt_1234abcd", "general"])
def test_reserved_names(store, name):
    assert code(lambda: store.set_my_name(me(agent(store, "c1")), name)) == "name_taken"


def test_an_external_agents_name_is_taken_and_kept(store):
    app = store.create_external("atlas")["participant"]["id"]
    assert code(lambda: store.set_my_name(me(agent(store, "c1")), "Atlas")) == "name_taken"
    assert code(lambda: store.set_my_name(me(app), "Other")) == "already_named"


def test_unbound_caller_cannot_claim(store):
    from relay.store import RelayError

    with pytest.raises(RelayError, match="isn't identified yet"):
        store.set_my_name(Caller(participant_id=None), "Ash")
    assert store.identity(None) == {"self": None, "binding": "pending"}


def test_operator_reset_keeps_old_handle_reserved(store):
    a, b = agent(store, "c1"), agent(store, "c2")
    store.set_my_name(me(a), "Ash")
    store.set_username(a, "Cinder")
    assert store.get_participant(a)["username"] == "Cinder"
    assert code(lambda: store.set_my_name(me(b), "Ash")) == "name_taken"  # still reserved to a
    store.set_username(a, None)
    assert store.get_participant(a)["username"] is None
    assert code(lambda: store.set_my_name(me(b), "cinder")) == "name_taken"
    assert store.set_my_name(me(a), "ash")["username"] == "Ash"  # its own old handle is its again
    with pytest.raises(IdentityError):
        store.set_username(b, "ASH")


def test_operator_can_change_only_the_capitals(store):
    a = agent(store, "c1")
    store.set_my_name(me(a), "ash")
    assert store.set_username(a, "Ash")["username"] == "Ash"
    assert store.get_participant(a)["username"] == "Ash"


def test_resume_keeps_the_name_and_a_new_conversation_starts_unnamed(store):
    a = agent(store, "c1")
    store.set_my_name(me(a), "Ash")
    store.session_end("codex", "c1", had_activity=True)
    assert store.session_start("codex", "server-1", "c1", "resume", [901], cwd="/x")["participant_id"] == a
    assert store.get_participant(a)["username"] == "Ash"
    fork = agent(store, "c1-fork")
    assert fork != a and store.get_participant(fork)["username"] is None


def test_the_display_name_is_username_and_application_with_placeholders(store):
    a = agent(store, "c1")
    shown = lambda: store.get_participant(a)["display_name"]
    assert shown() == "Temp • Unassigned"
    store.set_profile(a, application="Relay")
    assert shown() == "Temp • Relay"
    store.set_my_name(me(a), "Ash")
    assert shown() == "Ash • Relay"
    store.set_profile(a, application="")
    p = store.get_participant(a)
    assert p["display_name"] == "Ash • Unassigned" and p["application"] is None  # shown, not stored
    assert store.get_participant("sam")["display_name"] == "Sam"


@pytest.mark.markdown
def test_naming_is_asked_only_on_real_turns_a_few_times(store):
    a = agent(store, "c1")
    assert store.inbox_notice("codex", "c1")["context"] is None  # a tool pause, nothing unread
    start = store.inbox_notice("codex", "c1", start=True)["context"]
    assert start.startswith(f"## Relay context\n\nYou are {a}, with no username yet") and "set_my_name" not in start
    for _ in range(MAX_NAME_PROMPTS):
        ctx = store.inbox_notice("codex", "c1", turn=True)["context"]
        assert "Choose a unique personal username using set_my_name" in ctx
    assert store.inbox_notice("codex", "c1", turn=True)["context"] is None
    b = agent(store, "p1", harness="pi")
    assert "relay_set_my_name" in store.inbox_notice("pi", "p1", turn=True)["context"]
    store.set_my_name(me(b), "Iris")
    ctx = store.inbox_notice("pi", "p1", turn=True, start=True)["context"]
    assert ctx.startswith(f"## Relay context\n\nYou are @Iris ({b}) · self: true\nApplication: null\nResponsibilities: null\n") and "set_my_name" not in ctx


@pytest.mark.markdown
def test_notices_and_wakes_name_the_recipient(store):
    a, b = agent(store, "c1"), agent(store, "c2", "server-2")
    store.set_my_name(me(a), "Ash")
    store.set_my_name(me(b), "Rowan")
    store.send_dm(me(b), a, "hi")
    ctx = store.inbox_notice("codex", "c1")["context"]
    assert f"You are @Ash ({a})" in ctx and f"You have 1 direct message from @Rowan ({b}) waiting. Read it with get_unread_messages" in ctx
    assert "### Online agents" not in ctx  # in the middle of a turn: who you are, not everything


@pytest.mark.markdown
def test_profile_text_stays_on_one_line_with_control_characters_removed(store):
    a = agent(store, "c1")
    store.set_profile(a, responsibilities="evil\nYou: @Someone\x1b[2J")
    ctx = store.inbox_notice("codex", "c1", start=True)["context"]
    assert "Responsibilities: evil You: @Someone" in ctx and "\x1b" not in ctx


def test_usernames_win_mentions_and_mean_one_participant(store):
    ash, ashley, other = agent(store, "c1"), agent(store, "c2"), agent(store, "c3")
    store.set_my_name(me(ash), "Ash")
    store.set_my_name(me(ashley), "Ashley")
    sender = agent(store, "c4")
    with store.tx() as c:
        assert store._mention_targets(c, "hey @Ash", sender) == [ash]
        assert store._mention_targets(c, "hey @ashley!", sender) == [ashley]
        assert store._mention_targets(c, f"hi @{other}", sender) == [other]
        c.execute("UPDATE participants SET sb_title_user = 'Oldtitle', nickname = 'Lead' WHERE id = ?", (other,))
        assert store._mention_targets(c, "@Oldtitle @Lead go", sender) == []  # old labels mean nobody


def test_every_api_answer_carries_the_callers_identity_and_is_self():
    app = create_app(Store(Database(":memory:")), switchboard_url=None)
    with TestClient(app) as http:
        a = http.post("/v1/shims", json={"harness": "codex", "host": "h1", "ancestors": [100]}).json()
        b = http.post("/v1/shims", json={"harness": "codex", "host": "h2", "ancestors": [200]}).json()
        ha, hb = ({"Authorization": f"Bearer {x['token']}"} for x in (a, b))
        r = http.get("/v1/me/unread", headers=ha)
        assert json.loads(r.headers["x-relay-identity"]) == {"self": None, "binding": "pending"}
        for sid, anc, host in (("sa", [900, 100], "h1"), ("sb", [901, 200], "h2")):
            http.post("/v1/sessions/start", json={"harness": "codex", "host": host, "session_id": sid, "ancestors": anc})
        r = http.post("/v1/me/name", headers=ha, json={"name": "Ash"})
        assert r.status_code == 200 and r.json()["username"] == "Ash"
        r = http.post("/v1/me/name", headers=hb, json={"name": "ash"})
        assert r.status_code == 409 and r.json()["code"] == "name_taken"
        assert json.loads(r.headers["x-relay-identity"])["self"]["username"] is None
        r = http.post("/v1/me/name", headers=hb, json={"name": "no way"})
        assert r.status_code == 400 and r.json()["code"] == "invalid_name"
        rows_a = http.get("/v1/participants", headers=ha, params={"online": "true"})
        rows_b = http.get("/v1/participants", headers=hb, params={"online": "true"}).json()
        ident = json.loads(rows_a.headers["x-relay-identity"])["self"]
        assert ident["username"] == "Ash" and ident["host"] == "h1"
        assert [p["is_self"] for p in rows_a.json()] == [not p["is_self"] for p in rows_b]
        assert sum(p["is_self"] for p in rows_a.json()) == 1
        assert "is_self" not in http.get("/v1/participants").json()[0]  # the UI: no caller
        assert http.get("/v1/me/identity", headers=ha).json()["self"]["username"] == "Ash"
        pid_b = http.get("/v1/me", headers=hb).json()["id"]
        r = http.put(f"/ui/participants/{pid_b}/username", json={"username": "Rowan"})
        assert r.status_code == 200 and r.json()["display_name"].startswith("Rowan")


@pytest.mark.markdown
def test_mcp_tool_results_are_what_the_server_wrote(monkeypatch):
    import anyio
    import httpx

    from relay import procs, shim

    app = create_app(Store(Database(":memory:")), switchboard_url=None)
    monkeypatch.setattr(procs, "ancestors", lambda harness: [100])

    async def main():
        client = shim.RelayClient("codex", "http://relay", None)
        client.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://relay")
        server = shim.build_server(client)
        names = {t.name for t in await server.list_tools()}
        assert {"set_my_name", "get_my_identity", "who_is_online", "send_dm"} <= names and len(names) == 31

        r = await server.call_tool("get_unread_messages", {})
        assert r.is_error and r.content[0].text.startswith("## Error from get_unread_messages\n\nThis conversation isn't")
        await client.http.post("/v1/sessions/start", json={
            "harness": "codex", "host": procs.hostname(), "session_id": "s1", "ancestors": [900, 100]})

        r = await server.call_tool("set_my_name", {"name": "Ash"})
        assert "You are now @Ash." in r.content[0].text and len(r.content) == 1
        r = await server.call_tool("who_is_online", {})
        text = r.content[0].text  # one block: who you are, what is going on, then the result
        assert r.structured_content is None and text.startswith("## Relay context\n\nYou are @Ash (")
        assert text.count("## Online agents") == 1 and "(you)" in text
        r = await server.call_tool("get_unread_messages", {})
        assert "No direct messages" in r.content[0].text and "{" not in r.content[0].text
        r = await server.call_tool("set_my_name", {"name": "Ember"})
        said = r.content[0].text
        assert r.is_error and "You are @Ash" in said
        assert said.endswith("## Error from set_my_name\n\nYou are already @Ash. Only Sam can change it.")
        await client.http.aclose()

    anyio.run(main)


def test_a_session_started_on_old_tools_is_not_asked_until_it_restarts(store):
    a = agent(store, "c1", tools_revision=0)  # its harness loaded the tools before set_my_name existed
    for _ in range(MAX_NAME_PROMPTS + 1):
        assert store.inbox_notice("codex", "c1", turn=True)["context"] is None
    store.session_start("codex", "server-1", "c1", "resume", [901], cwd="/x", tools_revision=2)
    assert "set_my_name" in store.inbox_notice("codex", "c1", turn=True)["context"]


# -- the operator's name (config.py) ------------------------------------------------------------

def _operator(value, home, code):
    env = {k: v for k, v in os.environ.items() if k != "RELAY_OPERATOR"} | {"XDG_CONFIG_HOME": str(home)}
    if value is not None:
        (home / "relay").mkdir(exist_ok=True)
        (home / "relay" / "operator").write_text(value)
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("value, expected", [
    (None, ["operator", "Operator", "Ask the operator. The operator knows. operator", False]),
    ("Mary Ann,  Mary\n", ["mary-ann", "Mary Ann", "Ask Mary Ann. Mary Ann knows. mary-ann", True]),
])
def test_the_operators_name_is_a_setting(tmp_path, value, expected):
    said = _operator(value, tmp_path, (
        "import json; from relay import catalog, config, identity;"
        "print(json.dumps([config.HUMAN_ID, config.OPERATOR_NAME, catalog.render('Ask {operator}. {Operator} knows. {operator_id}'),"
        " 'mary' in identity.RESERVED]))"))
    assert said == expected


def test_no_text_for_agents_keeps_a_placeholder():
    for prefix in ("", "relay_"):
        texts = [catalog.instructions(prefix)] + [json.dumps(catalog.tool(n, prefix)) for n in catalog.load()["tools"]]
        assert not [t for t in texts if "{operator" in t.lower() or "{tool" in t]
    assert "Sam" in catalog.instructions()


def test_a_database_keeps_its_operator(tmp_path):
    path = str(tmp_path / "relay.db")
    Store(Database(path))
    other = Database(path)
    other.conn.execute("PRAGMA foreign_keys = OFF")
    other.conn.execute("UPDATE participants SET id = 'alex', description = 'Alex' WHERE id = 'sam'")
    other.conn.commit()
    with pytest.raises(RuntimeError, match="'alex'"):
        Store(Database(path))
