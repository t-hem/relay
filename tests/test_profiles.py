import pytest

from relay.db import Database
from relay.store import Forbidden, Store


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    return pid


def test_thomas_sets_application_and_responsibilities():
    store = Store(Database(":memory:"))
    a = agent(store, 1)
    p = store.set_profile(a, application="Lumi", responsibilities="FireRed routing and battle decisions")
    assert (p["application"], p["responsibilities"], p["responsibilities_source"]) == (
        "Lumi", "FireRed routing and battle decisions", "operator")
    assert store.applications() == ["Lumi"]
    store.set_profile(a, application="")
    assert store.get_participant(a)["application"] is None and store.get_participant(a)["responsibilities"]
    with pytest.raises(Forbidden):
        store.set_profile(a, application="x", actor=agent(store, 2))
    assert store.audit_entries()[0]["action"] == "participant.profile"
