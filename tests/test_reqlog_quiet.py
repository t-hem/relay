import logging

from relay.reqlog import QuietPolls


def keeps(name, msg, *args):
    return QuietPolls().filter(logging.LogRecord(name, logging.INFO, "f", 1, msg, args, None))


def access(method, path, status):
    return keeps("uvicorn.access", '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", method, path, "1.1", status)


def out(method, url, status):
    return keeps("httpx", 'HTTP Request: %s %s "%s %d %s"', method, url, "HTTP/1.1", status, "x")


def test_only_routine_polls_that_succeeded_are_left_out():
    assert not access("POST", "/v1/sessions/heartbeat", 200)
    assert not access("GET", "/ui/state?since=4", 200)
    assert not access("GET", "/ui/teams", 200)
    assert not out("GET", "http://127.0.0.1:7777/sessions", 200)
    assert access("GET", "/ui/teams", 500)
    assert access("PUT", "/ui/teams/members/agt_1", 200)
    assert access("POST", "/v1/sessions/heartbeat", 500)
    assert access("POST", "/v1/sessions/inbox", 401)
    assert access("POST", "/mcp", 200)
    assert out("GET", "http://127.0.0.1:7777/sessions", 502)
    assert out("POST", "http://relay/v1/channels/general/messages", 200)
    assert keeps("uvicorn.access", "something else")


def test_the_server_starts_with_the_filter_in_place(monkeypatch, tmp_path):
    import uvicorn

    from relay import api

    monkeypatch.setenv("RELAY_DB", str(tmp_path / "relay.db"))
    started = []

    def run(self):
        self.started = True
        started.append(self.config.app)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    api.main()
    assert started
    assert any(isinstance(f, QuietPolls) for f in logging.getLogger("uvicorn.access").filters)
