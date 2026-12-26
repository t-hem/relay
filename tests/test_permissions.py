import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    return pid


def test_every_agent_has_the_everyone_role_and_its_defaults(store):
    a = agent(store, 1)
    eff = store.effective_permissions(a)
    assert eff["roles"] == ["everyone"]
    p = eff["permissions"]
    assert p["channel.post"]["allowed"] and p["dm.send"]["allowed"]
    assert not p["channel.create"]["allowed"] and not p["mention.here"]["allowed"] and not p["team.spawn"]["allowed"]
    assert store.effective_permissions(HUMAN_ID)["permissions"]["team.stop"]["source"] == "operator"


def test_lead_bundle_and_ownership_for_channel_changes(store):
    lead, other = agent(store, 1), agent(store, 2)
    with pytest.raises(Forbidden) as err:
        store.create_channel("ops", created_by=other)
    assert "creating a channel isn't allowed" in str(err.value)
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    ch = store.create_channel("ops", "deploys", created_by=lead)
    store.update_channel(ch["id"], topic="deploys and rollbacks", actor=lead)
    store.set_participant_roles(other, ["lead"], actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.update_channel(ch["id"], topic="mine now", actor=other)  # not its creator
    store.set_channel_setting(ch["id"], "context_messages", value=5, actor=lead)
    with pytest.raises(Forbidden):
        store.set_channel_setting(ch["id"], "receive_immediate", participant_ids=[lead], actor=lead)
    assert [e["action"] for e in store.audit_entries()][:2] == ["participant.roles", "participant.roles"]


def test_channel_override_deny_hides_the_channel_everywhere(store):
    a, b = agent(store, 1), agent(store, 2)
    ch = store.create_channel("secret", created_by=HUMAN_ID)
    store.set_channel_override(ch["id"], "role", "everyone", "channel.view", "deny", actor=HUMAN_ID)
    store.set_channel_override(ch["id"], "participant", a, "channel.view", "allow", actor=HUMAN_ID)
    with pytest.raises(Forbidden):
        store.post_to_channel(Caller(b), "#secret", "hi")
    with pytest.raises(Forbidden):
        store.history(Caller(b), "#secret")
    # A deny on a participant beats an allow on its role, and a mention doesn't reach it.
    store.set_channel_override(ch["id"], "participant", b, "channel.view", "deny", actor=HUMAN_ID)
    store.set_channel_override(ch["id"], "role", "everyone", "channel.view", "allow", actor=HUMAN_ID)
    store.post_to_channel(Caller(a), "#secret", f"@{b} look")
    assert store.get_unread(Caller(b)) == []
    assert store.effective_permissions(b, ch["id"])["permissions"]["channel.view"]["source"].startswith("channel override: deny")


def test_access_taken_away_after_a_mention_hides_it(store):
    a, b = agent(store, 1), agent(store, 2)
    store.post_to_channel(Caller(a), "#general", f"@{b} ping")
    store.set_channel_override("general", "participant", b, "channel.view", "deny", actor=HUMAN_ID)
    assert store.get_unread(Caller(b)) == []
    store.set_channel_override("general", "participant", b, "channel.view", "inherit", actor=HUMAN_ID)
    assert len(store.get_unread(Caller(b))) == 1


def test_builtin_roles_cannot_be_deleted_and_custom_ones_clean_up(store):
    a = agent(store, 1)
    store.save_role("monitor", "Posts alerts", ["channel.post", "mention.group"], actor=HUMAN_ID)
    store.set_participant_roles(a, ["monitor"], actor=HUMAN_ID)
    store.set_channel_override("general", "role", "monitor", "mention.here", "allow", actor=HUMAN_ID)
    with pytest.raises(Exception):
        store.delete_role("lead", actor=HUMAN_ID)
    store.delete_role("monitor", actor=HUMAN_ID)
    assert store.effective_permissions(a)["roles"] == ["everyone"] and store.channel_overrides("general") == []


def test_routes(store):
    client = TestClient(create_app(store, sweep_interval=0, switchboard_url=None))
    a = agent(store, 1)
    body = client.get("/ui/roles").json()
    assert {r["id"] for r in body["roles"]} == {"everyone", "app", "lead"}
    assert any(p["key"] == "mention.here" for p in body["permissions"])
    assert client.put(f"/ui/participants/{a}/roles", json={"roles": ["lead"]}).json()["roles"] == ["lead", "everyone"]
    assert client.put("/ui/roles/bad id", json={"grants": []}).status_code == 400
    assert client.put("/ui/channels/1/overrides", json={"subject_kind": "role", "subject_id": "lead",
                                                       "permission": "mention.here", "effect": "allow"}).status_code == 200
    assert client.get(f"/ui/participants/{a}/permissions?channel=1").json()["permissions"]["mention.here"]["allowed"]
    assert client.get("/ui/audit").json()[0]["action"] == "channel.override"


def test_a_channel_denied_to_everyone_can_be_opened_to_a_role_and_to_one_agent(store):
    lead, monitor, other = agent(store, 1), agent(store, 2), agent(store, 3)
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    ch = store.create_channel("reports", created_by=HUMAN_ID)["id"]
    for permission in ("channel.view", "channel.post", "mention.user"):
        store.set_channel_override(ch, "role", "everyone", permission, "deny", actor=HUMAN_ID)
        store.set_channel_override(ch, "role", "lead", permission, "allow", actor=HUMAN_ID)
        store.set_channel_override(ch, "participant", monitor, permission, "allow", actor=HUMAN_ID)

    def can(pid, permission="channel.view"):
        return store.effective_permissions(pid, ch)["permissions"][permission]["allowed"]

    assert can(lead) and can(monitor) and not can(other)
    store.post_to_channel(Caller(monitor), "reports", "daily report")
    with pytest.raises(Forbidden):
        store.post_to_channel(Caller(other), "reports", "hello")
    # The most specific override decides, in both directions.
    store.set_channel_override(ch, "participant", lead, "channel.view", "deny", actor=HUMAN_ID)
    assert not can(lead)
    store.set_channel_override(ch, "participant", lead, "channel.view", "inherit", actor=HUMAN_ID)
    store.set_channel_override(ch, "role", "lead", "channel.view", "deny", actor=HUMAN_ID)
    assert not can(lead)


def can(store, pid, permission, ch=None):
    return store.effective_permissions(pid, ch)["permissions"][permission]["allowed"]


def both(store):
    """Thomas's example: lead may do everything, system-admin everything but teams, and one agent has both."""
    a = agent(store, 1)
    team = ["team.spawn", "team.resume", "team.stop"]
    store.save_role("system-admin", "", ["channel.create", "mention.here"], actor=HUMAN_ID, denies=team)
    store.set_participant_roles(a, ["system-admin", "lead"], actor=HUMAN_ID)
    ch = store.create_channel("reports", created_by=HUMAN_ID)["id"]
    store.set_channel_override(ch, "role", "everyone", "channel.view", "deny", actor=HUMAN_ID)
    store.set_channel_override(ch, "role", "lead", "channel.view", "allow", actor=HUMAN_ID)
    return a, ch


def test_the_topmost_role_that_says_something_decides(store):
    a, ch = both(store)
    assert store.effective_permissions(a)["roles"] == ["lead", "system-admin", "everyone"]
    assert can(store, a, "team.spawn") and can(store, a, "mention.here")  # the second only from system-admin
    store.order_roles(["system-admin", "lead", "app"], actor=HUMAN_ID)
    assert store.effective_permissions(a)["roles"] == ["system-admin", "lead", "everyone"]
    assert not can(store, a, "team.spawn")
    assert store.effective_permissions(a)["permissions"]["team.spawn"]["source"] == "role system-admin denies it"
    store.save_role("system-admin", "", [], actor=HUMAN_ID)  # inherits now: one step down, to lead
    assert can(store, a, "team.spawn") and not can(store, a, "mention.here")
    assert can(store, a, "dm.send")  # and down to everyone


def test_a_channel_goes_agent_then_roles_in_order_then_the_roles_themselves(store):
    a, ch = both(store)
    assert can(store, a, "channel.view", ch)
    store.set_channel_override(ch, "role", "system-admin", "channel.view", "deny", actor=HUMAN_ID)
    assert can(store, a, "channel.view", ch)  # lead is above
    store.order_roles(["system-admin", "lead"], actor=HUMAN_ID)
    assert not can(store, a, "channel.view", ch)
    store.set_channel_override(ch, "role", "system-admin", "channel.view", "inherit", actor=HUMAN_ID)
    assert can(store, a, "channel.view", ch)  # down to lead, in the channel
    store.save_role("system-admin", "", [], actor=HUMAN_ID, denies=["channel.view"])
    assert can(store, a, "channel.view", ch) and not can(store, a, "channel.view")  # the channel comes before any role
    store.set_channel_override(ch, "participant", a, "channel.view", "deny", actor=HUMAN_ID)
    assert not can(store, a, "channel.view", ch)


def test_everyone_stays_last_and_new_roles_go_above_it(store):
    ids = lambda: [r["id"] for r in store.list_roles()]  # noqa: E731
    assert ids() == ["lead", "app", "everyone"]
    store.save_role("xx", "", [], actor=HUMAN_ID)
    store.order_roles(["everyone", "xx"], actor=HUMAN_ID)
    assert ids() == ["xx", "lead", "app", "everyone"]
    store.save_role("yy", "", [], actor=HUMAN_ID)
    assert ids() == ["xx", "lead", "app", "yy", "everyone"]
    with pytest.raises(Exception):
        store.order_roles(["nope"], actor=HUMAN_ID)
    with pytest.raises(Exception):
        store.save_role("yy", "", ["dm.send"], actor=HUMAN_ID, denies=["dm.send"])


def test_the_page_saves_denies_and_the_order(store):
    client = TestClient(create_app(store, sweep_interval=0, switchboard_url=None))
    r = client.put("/ui/roles/admin", json={"grants": ["dm.send"], "denies": ["team.spawn"]}).json()
    assert (r["grants"], r["denies"]) == (["dm.send"], ["team.spawn"])
    assert [r["id"] for r in client.put("/ui/role-order", json={"ids": ["admin", "lead"]}).json()] == ["admin", "lead", "app", "everyone"]
