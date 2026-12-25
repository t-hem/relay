"""Relay stops cleanly while agents' long polls and a web page are waiting for news."""

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request


def test_waiting_requests_end_by_themselves_when_relay_stops(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {**os.environ, "RELAY_DB": str(tmp_path / "relay.db"), "RELAY_PORT": str(port), "RELAY_BIND": "127.0.0.1",
           "RELAY_SWITCHBOARD_URL": "http://127.0.0.1:9"}

    def post(path, body, timeout=30):
        req = urllib.request.Request(url + path, json.dumps(body).encode(), {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)

    with open(tmp_path / "log", "w+") as log:
        server = subprocess.Popen([sys.executable, "-c", "from relay.api import main; main()"], env=env, stdout=log, stderr=log)
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(url + "/ui/state", timeout=2).close()
                    break
                except OSError:
                    time.sleep(0.1)
            session = {"harness": "claude-code", "session_id": "s1"}
            post("/v1/sessions/start", {**session, "host": "h", "source": "startup", "ancestors": [101], "cwd": "/x"})
            answers, page = [], urllib.request.urlopen(url + "/ui/events", timeout=30)
            assert page.readline() == b"event: hello\n"
            polls = [threading.Thread(target=lambda: answers.append(post("/v1/sessions/wait", {**session, "timeout": 50})))
                     for _ in range(3)]
            for t in polls:
                t.start()
            time.sleep(1.5)
            assert answers == []  # still waiting
            server.send_signal(signal.SIGTERM)
            page.read()  # ends rather than being cut off
            for t in polls:
                t.join(10)
            server.wait(10)
        finally:
            server.kill()
        log.seek(0)
        text = log.read()
    assert [(status, a["current"], a["wake"]) for status, a in answers] == [(200, True, None)] * 3, text
    assert "Application shutdown complete" in text
    assert "Traceback" not in text and "ERROR" not in text, text
