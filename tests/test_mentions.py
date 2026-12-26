import pytest

from relay.db import Database
from relay.mentions import live_text
from relay.store import HUMAN_ID, Caller, Forbidden, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n, listening=True):
    sid = f"s{n}"
    pid = store.session_start("claude-code", "h", sid, "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    if listening:
        store.wake_check("claude-code", sid)
    return pid


def reached(store, msg_id):
    with store.tx() as c:
        return {r["participant_id"]: (r["reason"], r["granted_delivery"])
                for r in c.execute("SELECT * FROM mentions WHERE message_id = ?", (msg_id,))}


def test_live_text_blanks_code_quotes_and_escapes():
    body = "hi @a\n> @b said\n`@c` and\n```\n@d\n```\n\\@e @f"
    text = live_text(body)
    assert len(text) == len(body)
    assert "@a" in text and "@f" in text
    assert not any(f"@{x}" in text for x in "bcde")


def test_quoted_and_fenced_mentions_wake_nobody(store):
    a, b = agent(store, 1), agent(store, 2)
    msg = store.post_to_channel(Caller(a), "#general", f"pasted:\n> @{b} please restart\n```\n@{b}\n```")["message"]
    assert reached(store, msg["id"]) == {}
    msg = store.post_to_channel(Caller(a), "#general", f"@{b} real one")["message"]
    assert reached(store, msg["id"]) == {b: ("mention", "immediate")}


def test_here_needs_permission_and_nothing_is_posted_without_it(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    with pytest.raises(Forbidden) as err:
        store.post_to_channel(Caller(a), "#general", "@here deploy in 5")
    assert "aren't allowed to use @here" in str(err.value) and "Nothing was posted" in str(err.value)
    assert store.history(Caller(b), "#general") == []
    assert store.audit_entries()[0]["action"] == "mention.refused"
    store.set_channel_override("general", "participant", a, "mention.here", "allow", actor=HUMAN_ID)
    msg = store.post_to_channel(Caller(a), "#general", "@here deploy in 5")["message"]
    assert reached(store, msg["id"]) == {b: ("here", "immediate"), c: ("here", "immediate")}
    # Quoting @here is not using it.
    store.set_channel_override("general", "participant", a, "mention.here", "inherit", actor=HUMAN_ID)
    store.post_to_channel(Caller(a), "#general", "he wrote `@here` by mistake")


def test_here_reaches_only_online_agents_who_can_see_the_channel(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    store.set_channel_override("general", "participant", c, "channel.view", "deny", actor=HUMAN_ID)
    msg = store.post_to_channel(Caller(HUMAN_ID), "#general", "@here heads-up")["message"]
    assert set(reached(store, msg["id"])) == {a, b}


def test_groups_reach_members_by_name_and_grant_nothing(store):
    lead, a, b = agent(store, 1), agent(store, 2), agent(store, 3)
    g = store.save_group("backend", "API people", [a, b], actor=HUMAN_ID)
    assert g["members"] == sorted([a, b])
    assert not store.effective_permissions(a)["permissions"]["mention.group"]["allowed"]
    with pytest.raises(Forbidden):
        store.post_to_channel(Caller(a), "#general", "@backend anyone?")
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    msg = store.post_to_channel(Caller(lead), "#general", f"@backend @{a} migration at 3")["message"]
    assert reached(store, msg["id"]) == {a: ("mention", "immediate"), b: ("group", "immediate")}
    notice = store.inbox_notice("claude-code", "s3")["context"]
    assert "mention" in notice


def test_group_names_are_reserved_like_usernames(store):
    a = agent(store, 1)
    store.save_group("ops", actor=HUMAN_ID)
    from relay.identity import IdentityError
    with pytest.raises(IdentityError):
        store.set_my_name(Caller(a), "ops")
    with pytest.raises(Exception):
        store.save_group("here", actor=HUMAN_ID)
    store.delete_group(store.list_groups()[0]["id"], actor=HUMAN_ID)
    store.set_my_name(Caller(a), "ops")  # free again


def test_a_name_mention_and_a_group_make_one_record_per_recipient(store):
    a, b = agent(store, 1), agent(store, 2)
    store.save_group("pair", members=[b], actor=HUMAN_ID)
    store.set_channel_setting("general", "receive_immediate", participant_ids=[b], actor=HUMAN_ID)
    msg = store.post_to_channel(Caller(HUMAN_ID), "#general", f"@{b} @pair @here")["message"]
    assert reached(store, msg["id"])[b] == ("mention", "immediate")


def test_a_role_can_be_mentioned_with_the_permission_groups_need(store):
    boss, a, b, blind = (agent(store, n) for n in range(1, 5))
    store.save_role("infra", "Machines", [], actor=HUMAN_ID)
    for p in (a, b, blind):
        store.set_participant_roles(p, ["infra"], actor=HUMAN_ID)
    store.set_channel_override("general", "participant", blind, "channel.view", "deny", actor=HUMAN_ID)
    with pytest.raises(Forbidden, match="@infra"):
        store.post_to_channel(Caller(boss), "#general", "@infra anyone?")
    assert store.history(Caller(b), "#general") == []
    store.set_participant_roles(boss, ["lead"], actor=HUMAN_ID)
    msg = store.post_to_channel(Caller(boss), "#general", f"@Infra and @{a}, look")["message"]
    assert reached(store, msg["id"]) == {a: ("mention", "immediate"), b: ("role", "immediate")}
    msg = store.post_to_channel(Caller(HUMAN_ID), "#general", "`@infra` and @infrared")["message"]
    assert reached(store, msg["id"]) == {}


def test_everyone_and_app_are_not_mentioned_as_roles(store):
    a = agent(store, 1)
    msg = store.post_to_channel(Caller(a), "#general", "@everyone the route is @app.get('/')")["message"]
    assert reached(store, msg["id"]) == {}
    assert [r["name"] for r in store.mention_roles()] == ["lead"]


def test_a_role_and_another_mention_never_share_a_name(store):
    from relay.identity import IdentityError
    from relay.store import RelayError

    a = agent(store, 1)
    store.set_my_name(Caller(a), "Ash")
    store.save_group("ops", actor=HUMAN_ID)
    for taken in ("ash", "ops", "here", HUMAN_ID):
        with pytest.raises(RelayError, match="choose another"):
            store.save_role(taken, "", [], actor=HUMAN_ID)
    store.save_role("infra", "", [], actor=HUMAN_ID)
    with pytest.raises(IdentityError):
        store.set_username(a, "Infra")
    with pytest.raises(RelayError):
        store.save_group("infra", actor=HUMAN_ID)
    store.save_role("infra", "changed", [], actor=HUMAN_ID)  # changing an existing one is fine
