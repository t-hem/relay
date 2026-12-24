import time

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Conflict, Forbidden, NotFound, Store


@pytest.fixture
def store():
    return Store(Database(":memory:"))


def agent(store, n):
    pid = store.session_start("claude-code", "h", f"s{n}", "startup", [100 + n], cwd="/x")["participant_id"]
    store.register_shim("claude-code", "h", [100 + n])
    return pid


def test_create_list_and_overlap_on_a_shared_resource(store):
    a, b = agent(store, 1), agent(store, 2)
    t1 = store.create_task(a, "Check route planner regression", application="Lumi",
                           resources=["tom-ai-machine", "routing tests"])
    assert t1["ref"] == "T1" and t1["state"] == "active" and t1["overlaps"] == [] and t1["revision"] == 1
    t2 = store.create_task(b, "Restart the routing test runner", resources=["Routing Tests/"])
    assert [(o["task"], o["owner_id"], o["resource"]) for o in t2["overlaps"]] == [("T1", a, "Routing Tests/")]
    assert store.get_task(a, "T1")["overlaps"][0]["task"] == "T2"  # shown on both
    assert [t["ref"] for t in store.list_tasks(a, application="lumi")] == ["T1"]
    assert {t["ref"] for t in store.list_tasks(a, resource="tom-ai")} == {"T1"}
    assert [t["ref"] for t in store.list_tasks(b, mine=True)] == ["T2"]


def test_revisions_refuse_stale_edits_with_the_current_task(store):
    a = agent(store, 1)
    t = store.create_task(a, "Verify save recovery", resources=["emulator 2"])
    t = store.update_task(a, t["id"], 1, state="waiting", blocker="T42")
    assert (t["revision"], t["state"], t["blocker"]) == (2, "waiting", "T42")
    with pytest.raises(Conflict) as err:
        store.update_task(a, t["id"], 1, state="active")
    assert err.value.current["revision"] == 2 and "revision 2" in str(err.value)
    with pytest.raises(Exception):
        store.update_task(a, t["id"], 2, state="done")  # finishing goes through finish_task


def test_only_owner_collaborators_lead_or_thomas_change_a_task(store):
    a, b, c, lead = agent(store, 1), agent(store, 2), agent(store, 3), agent(store, 4)
    t = store.create_task(a, "Port the parser", collaborators=[b])
    store.update_task(b, t["id"], 1, scope="lexer only")
    with pytest.raises(Forbidden):
        store.update_task(c, t["id"], 2, scope="mine now")
    with pytest.raises(Forbidden):
        store.create_task(c, "Do this", owner_id=a)  # needs task.manage_team
    store.set_participant_roles(lead, ["lead"], actor=HUMAN_ID)
    delegated = store.create_task(lead, "Review the parser port", owner_id=c)
    assert delegated["lead_id"] == lead and delegated["owner_id"] == c
    store.update_task(lead, delegated["id"], 1, state="blocked", blocker="T1")
    store.update_task(HUMAN_ID, t["id"], 2, state="blocked")


def test_finishing_keeps_history_and_stops_nobody(store):
    a = agent(store, 1)
    t = store.create_task(a, "Fix flaky test", resources=["ci"])
    done = store.finish_task(a, t["ref"], "done", "fixed in 3f2a1c")
    assert (done["state"], done["blocker"], done["note"], done["permitted"]) == ("done", None, "fixed in 3f2a1c", ["update"])
    assert store.list_tasks(a) == [] and store.list_tasks(a, include_finished=True)[0]["ref"] == "T1"
    assert store.get_participant(a)["status"] == "online"
    with pytest.raises(Exception):
        store.finish_task(a, t["id"])


def test_private_tasks_stay_with_the_people_on_them(store):
    a, b, c = agent(store, 1), agent(store, 2), agent(store, 3)
    t = store.create_task(a, "Rotate the staging key", private=True, collaborators=[b], resources=["staging"])
    assert [x["ref"] for x in store.list_tasks(b)] == ["T1"] and store.list_tasks(c) == []
    with pytest.raises(NotFound):
        store.get_task(c, t["id"])
    other = store.create_task(c, "Deploy to staging", resources=["staging"])
    assert other["overlaps"] == []  # c can't see the private task, so no overlap is revealed
    assert store.list_tasks(HUMAN_ID)[0]["private"] in (True, False)


def test_offline_owner_marks_a_task_stale_and_is_asked_on_return(store):
    a = agent(store, 1)
    t = store.create_task(a, "Long migration")
    with store.tx() as c:
        c.execute("UPDATE participants SET last_seen = 0 WHERE id = ?", (a,))
        c.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.time() - 7200, t["id"]))
    assert store.get_task(a, t["id"])["stale"] and store.get_task(a, t["id"])["state"] == "active"
    note = store.inbox_notice("claude-code", "s1", start=True)["context"]
    assert "T1" in note and "update_task" in note


def test_routes():
    with TestClient(create_app(Store(Database(":memory:")), switchboard_url=None)) as http:
        token = http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [100]}).json()["token"]
        http.post("/v1/sessions/start", json={"harness": "claude-code", "host": "h", "session_id": "sa", "ancestors": [900, 100]})
        h = {"Authorization": f"Bearer {token}"}
        t = http.post("/v1/tasks", headers=h, json={"action": "Check GPU memory", "resources": ["gpu0"]}).json()
        assert t["ref"] == "T1"
        r = http.patch("/v1/tasks/T1", headers=h, json={"revision": 5, "state": "blocked"})
        assert r.status_code == 409 and r.json()["current"]["revision"] == 1
        assert http.patch("/v1/tasks/T1", headers=h, json={"revision": 1, "state": "blocked"}).json()["revision"] == 2
        assert http.post("/v1/tasks/T1/finish", headers=h, json={"note": "ok"}).json()["state"] == "done"
        assert http.get("/v1/tasks", headers=h, params={"include_finished": "true"}).json()[0]["state"] == "done"
        assert http.get("/ui/tasks", params={"include_finished": "true"}).json()[0]["ref"] == "T1"
