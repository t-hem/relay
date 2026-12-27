import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.db import Database
from relay.store import Store


def test_end_to_end_over_http():
    app = create_app(Store(Database(":memory:")), switchboard_url=None)
    with TestClient(app) as http:
        assert http.get("/v1/me/unread").status_code == 401

        a = http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [100]}).json()
        b = http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [200]}).json()
        ha = {"Authorization": f"Bearer {a['token']}"}
        hb = {"Authorization": f"Bearer {b['token']}"}
        assert http.get("/v1/me", headers=ha).json() == {"bound": False}

        for sid, anc in (("sa", [900, 100]), ("sb", [901, 200])):
            r = http.post(
                "/v1/sessions/start",
                json={"harness": "claude-code", "host": "h", "session_id": sid, "ancestors": anc},
            )
            assert r.json()["bound"]

        me_a = http.get("/v1/me", headers=ha).json()
        me_b = http.get("/v1/me", headers=hb).json()
        r = http.post("/v1/dms", headers=ha, json={"recipient_id": me_b["id"], "body": "ping"})
        assert r.status_code == 200 and r.json()["message"]["granted_delivery"] == "normal"

        assert [m["body"] for m in http.get("/v1/me/unread", headers=hb).json()] == ["ping"]
        hist = http.get("/v1/history", headers=hb, params={"with": me_a["id"]}).json()
        assert [m["body"] for m in hist] == ["ping"]

        r = http.post("/v1/channels/general/messages", headers=hb, json={"body": "hello all"})
        assert r.status_code == 200
        assert http.get("/v1/history", headers=ha, params={"with": "#general"}).json()[0]["body"] == "hello all"

        r = http.post("/v1/dms", headers=ha, json={"recipient_id": "agt_missing", "body": "x"})
        assert r.status_code == 404 and "error" in r.json()

        online = http.get("/v1/participants", params={"online": "true"}).json()
        assert {p["id"] for p in online} == {me_a["id"], me_b["id"]}


def test_web_ui_routes():
    app = create_app(Store(Database(":memory:")), switchboard_url=None)
    with TestClient(app) as http:
        assert "<title>Relay</title>" in http.get("/").text
        state = http.get("/ui/state").json()
        general = next(c for c in state["conversations"] if c["name"] == "general")
        assert http.post("/ui/channels/general/messages", json={"body": "hi agents"}).status_code == 200
        msgs = http.get(f"/ui/conversations/{general['id']}/messages").json()
        assert msgs[0]["sender_id"] == "thomas" and msgs[0]["body"] == "hi agents"
        agent = http.post("/ui/external", json={"username": "lumi"}).json()["participant"]["id"]
        r = http.post("/ui/dms", json={"recipient_id": agent, "body": "hello Lumi"})
        assert r.status_code == 200


@pytest.mark.markdown
def test_wait_long_polls_until_a_wake():
    import threading
    import time

    store = Store(Database(":memory:"))
    app = create_app(store, switchboard_url=None)
    with TestClient(app) as http:
        http.post("/v1/shims", json={"harness": "claude-code", "host": "h", "ancestors": [200]})
        b = http.post(
            "/v1/sessions/start", json={"harness": "claude-code", "host": "h", "session_id": "sb", "ancestors": [901, 200]}
        ).json()["participant_id"]
        ref = {"harness": "claude-code", "session_id": "sb"}
        assert http.post("/v1/sessions/wait", json={**ref, "timeout": 0}).json() == {"current": True, "wake": None}

        def later():
            time.sleep(1.2)
            http.post("/ui/dms", json={"recipient_id": b, "body": "now"})

        threading.Thread(target=later).start()
        started = time.monotonic()
        r = http.post("/v1/sessions/wait", json={**ref, "timeout": 10}).json()
        assert "Thomas, your operator" in r["wake"] and time.monotonic() - started < 5
        assert http.post("/v1/sessions/wait", json={"harness": "claude-code", "session_id": "nope"}).json()["current"] is False


def test_another_machine_pushes_its_switchboard_sessions():
    store = Store(Database(":memory:"))
    app = create_app(store, switchboard_url=None)
    with TestClient(app) as http:
        http.post("/v1/shims", json={"harness": "claude-code", "host": "far", "ancestors": [200]})
        pid = http.post(
            "/v1/sessions/start", json={"harness": "claude-code", "host": "far", "session_id": "s", "ancestors": [901, 200]}
        ).json()["participant_id"]
        session = {"id": "sb1", "pid": 200, "status": "running", "agent": "claude",
                   "titles": {"user": "Debt-Management Claude"}, "env": {"SECRET": "x"}}
        assert http.post("/v1/switchboard/sessions", json={"host": "near", "sessions": [session]}).json() == {"changed": 0, "launches": [], "stops": [], "prompts": [], "attention": []}
        assert http.post("/v1/switchboard/sessions", json={"host": "far", "sessions": [session]}).json() == {"changed": 1, "launches": [], "stops": [], "prompts": [], "attention": []}
        p = store.get_participant(pid)
        assert (p["switchboard_session_id"], p["harness_profile"], p["display_name"]) == ("sb1", "claude", "Temp • Unassigned")


def test_slim_keeps_only_what_relay_reads():
    from relay.switchboard import slim

    [s] = slim([{"id": "a", "pid": 1, "env": {"K": "v"}, "titles": {"user": "T", "x": 1},
                 "conversation": {"id": "c", "harness": "codex", "path": "/p"}}])
    assert "env" not in s and "titles" not in s
    assert s["conversation"] == {"harness": "codex", "id": "c", "profile": None}
