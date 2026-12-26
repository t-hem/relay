"""Files on messages: copies that don't change, for those who can read the message, for a while."""

import asyncio
import hashlib
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from relay import filecopy, shim
from relay.api import create_app
from relay.db import Database
from relay.store import HUMAN_ID, Caller, Forbidden, NotFound, RelayError, Store
from test_acks import agent
from test_external import external, rpc, serving

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40


@pytest.fixture
def store(tmp_path):
    return Store(Database(str(tmp_path / "db" / "r.db")))


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr("relay.api.WAKE_WAIT", 0.0)  # nobody here confirms a wake


@pytest.fixture
def http(store):
    with serving(store) as url, httpx.Client(base_url=url) as c:
        yield c


def put(store, who, data, name="app.log"):
    up = store.begin_upload(who, name, len(data))
    up.write(data)
    return store.finish_upload(up)["file_id"]


def sent(store, a, b, data, name="app.log"):
    fid = put(store, a, data, name)
    store.send_dm(Caller(a), b, "see the file", files=[fid])
    return fid


def token(store, pid):
    return store._one("SELECT token FROM shims WHERE participant_id = ?", (pid,))["token"]


class Local(shim.RelayClient):
    """An agent's shim, already registered."""

    def __init__(self, store, pid, url):
        super().__init__("claude-code", url, None)
        self.token = token(store, pid)
        self.store, self.pid, self.url = store, pid, url


def call(client, name, **args):
    client = Local(client.store, client.pid, client.url)  # each run has its own event loop
    out = asyncio.run(shim.build_server(client).call_tool(name, args))
    return out.content[0].text if hasattr(out, "content") else out[0].text


def on_disk(store):
    return sorted(p.name for p in store.files_dir.iterdir())


# -- through the shim, as agents use it ----------------------------------------------------------


def test_an_agent_sends_a_log_and_another_reads_searches_and_saves_it(store, http, tmp_path):
    a, b = agent(store, 1), agent(store, 2)
    url = str(http.base_url)
    log = tmp_path / "server.log"
    log.write_text("".join(f"line {i}\n" for i in range(1, 1001)))
    before = log.read_bytes()
    call(Local(store, a, url), "send_dm", recipient_id=b, message="See line 700", files=[str(log)])
    log.rename(tmp_path / "server.log.1")  # rotated
    log.write_text("new\n")
    f = store.list_files(b)[0]
    text = call(Local(store, b, url), "get_unread_messages")
    assert f["file_id"] in text and "server.log" in text and "read_file" in text and "line 699" not in text
    said = call(Local(store, b, url), "read_file", file_id=f["file_id"], start_line=699, end_line=701)
    assert " 699 | line 699\n 700 | line 700\n 701 | line 701\n" in said and '"next_line": null' in said
    said = call(Local(store, b, url), "search_file", file_id=f["file_id"], text="LINE 70", context=0)
    assert "> 70 | line 70\n…\n>700 | line 700" in said and '"matching_lines_shown": 11' in said
    said = call(Local(store, b, url), "download_file", file_id=f["file_id"], path=str(tmp_path / "got.log"))
    assert "(checked)" in said and (tmp_path / "got.log").read_bytes() == before
    assert f["sha256"] == hashlib.sha256(before).hexdigest()
    assert f["file_id"] in call(Local(store, b, url), "list_files", recipient_or_channel=a)


def test_downloads_only_go_where_they_may(store, http, tmp_path):
    a, b = agent(store, 1), agent(store, 2)
    client = Local(store, b, str(http.base_url))
    fid = sent(store, a, b, b"new", "../../.bashrc")
    there = tmp_path / "bashrc"
    there.write_text("mine")
    get = lambda **kw: call(client, "download_file", file_id=fid, **kw)  # noqa: E731
    assert "exists already" in get(path=str(tmp_path)) and "exists already" in get(path=str(there))
    assert there.read_text() == "mine"
    assert "not an absolute path" in get(path="x/y") and "no folder" in get(path=str(tmp_path / "no" / "x"))
    (tmp_path / "link").symlink_to(tmp_path / "elsewhere")
    assert "exists already" in get(path=str(tmp_path / "link")) and not (tmp_path / "elsewhere").exists()
    assert "File saved" in get(path=str(there), overwrite=True) and there.read_bytes() == b"new"
    store._all("UPDATE files SET sha256 = 'x'")
    assert "didn't arrive complete" in get(path=str(tmp_path / "bad")) and not (tmp_path / "bad").exists()
    assert not list(tmp_path.glob("*.part")) and not list(tmp_path.glob(".*.part"))


def test_what_cant_be_attached_sends_nothing(store, http, tmp_path):
    a, b = agent(store, 1), agent(store, 2)
    client = Local(store, a, str(http.base_url))
    os.mkfifo(tmp_path / "pipe")
    good, big = tmp_path / "a", tmp_path / "big"
    good.write_text("x")
    big.write_bytes(b"x" * 3_000_000)
    store.set_file_limit("file_mb", 2)
    for files, why in (([str(tmp_path)], "not a file"), ([str(tmp_path / "pipe")], "not a file"), (["a"], "absolute path"), ([str(tmp_path / "none")], "can't be read"),
                       ([str(good), str(big)], "too large"), ([str(good)] * 11, "At most 10")):
        said = call(client, "send_dm", recipient_id=b, message="x", files=files)
        assert why in said and "Nothing was sent" in said, said
    assert store._one("SELECT COUNT(*) FROM messages")[0] == 0 and not any(n.endswith(".part") for n in on_disk(store))


# -- who may have it -----------------------------------------------------------------------------


def test_a_file_goes_with_its_message_and_an_id_is_not_enough(store):
    a, b, c = (agent(store, n) for n in (1, 2, 3))
    fid = put(store, a, b"secret")
    for who in (b, HUMAN_ID):
        with pytest.raises(NotFound):
            store.get_file(who, fid)  # not sent yet
    with pytest.raises(NotFound):
        store.post_to_channel(Caller(b), "#general", "look", files=[fid])  # someone else's upload
    store.send_dm(Caller(a), b, "for you", files=[fid])
    assert store.read_file(b, fid)["lines"][0]["text"] == "secret" and store.get_file(HUMAN_ID, fid)
    for what in (store.get_file, store.read_file, store.open_file, lambda v, f: store.search_file(v, f, "s")):
        with pytest.raises(NotFound):
            what(c, fid)
    with pytest.raises(RelayError, match="already sent"):
        store.post_to_channel(Caller(a), "#general", "all of you", files=[fid])
    assert store._one("SELECT COUNT(*) FROM messages")[0] == 1  # the refused posts left nothing
    assert store.list_files(c) == [] and [f["file_id"] for f in store.list_files(b)] == [fid]


def test_losing_the_channel_loses_its_files(store):
    a, b = agent(store, 1), agent(store, 2)
    cid = store._one("SELECT id FROM conversations WHERE name = 'general'")["id"]
    fid = put(store, a, b"x")
    store.post_to_channel(Caller(a), "#general", "x", files=[fid])
    assert store.read_file(b, fid) and store.list_files(b, "#general")
    store.set_channel_override(cid, "participant", b, "channel.view", "deny", HUMAN_ID)
    with pytest.raises(NotFound):
        store.read_file(b, fid)
    with pytest.raises((NotFound, Forbidden)):
        store.list_files(b, "#general")
    assert store.list_files(b) == []


def test_the_page_shows_images_but_runs_nothing(store):
    a, b = agent(store, 1), agent(store, 2)
    http = TestClient(create_app(store, switchboard_url=None))
    html, svg = b"<script>alert(1)</script>", b"<svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'/>"
    for name, data, kind, how in (("a.png", PNG, "image/png", "inline"), ("a.html", html, "text/plain", "inline"), ("a.svg", svg, "text/plain", "inline"),
                                  ("fake.png", b"\0\1\2", "application/octet-stream", "attachment"), ('q"\r\nX: 1.log', b"x", "text/plain", "inline")):
        fid = sent(store, a, b, data, name)
        r = http.get(f"/ui/files/{fid}/content?view=true")
        assert r.content == data and r.headers["content-type"].startswith(kind) and r.headers["content-disposition"].startswith(how), name
        assert r.headers["x-content-type-options"] == "nosniff" and "sandbox" in r.headers["content-security-policy"] and "x" not in r.headers
        assert http.get(f"/ui/files/{fid}/content").headers["content-disposition"].startswith("attachment")
    assert http.get(f"/v1/files/{fid}/content").status_code == 401
    up = http.post("/ui/files?name=note.txt&size=2", content=b"hi").json()
    assert http.post("/ui/dms", json={"recipient_id": a, "body": "x", "files": [up["file_id"]]}).status_code == 200
    [m] = http.get(f"/ui/conversations/{store._one('SELECT conversation_id AS c FROM messages ORDER BY id DESC')['c']}/messages").json()
    assert m["files"][0]["name"] == "note.txt" and store.read_file(a, up["file_id"])["total_lines"] == 1


def test_nothing_of_a_file_is_logged(store, http):
    a, b = agent(store, 1), agent(store, 2)
    head = {"Authorization": f"Bearer {token(store, a)}"}
    fid = http.post("/v1/files?name=x.log", content=b"hush-hush\n" * 3, headers=head).json()["file_id"]
    http.post("/v1/dms", json={"recipient_id": b, "body": "x", "files": [fid]}, headers=head)
    for part in ("content", "lines", "search?text=hush"):
        assert "hush-hush" in http.get(f"/v1/files/{fid}/{part}", headers=head).text
    time.sleep(0.2)
    rows = [dict(r) for r in store._all("SELECT * FROM request_log")]
    assert any("/v1/files" in r["path"] for r in rows) and "hush-hush" not in str(rows)


# -- reading text --------------------------------------------------------------------------------


@pytest.mark.parametrize("data,lines", [
    (b"", []), (b"a", ["a"]), (b"a\n", ["a"]), (b"a\n\nb", ["a", "", "b"]), (b"a\r\nb\r\n", ["a", "b"]), ("naïve 日本\n🙂".encode(), ["naïve 日本", "🙂"]),
    (b"ok " * 20 + b"\xff bad\n", ["ok " * 20 + "\ufffd bad"]), (b"\x1b[31mred\ttab\rx", ["␛[31mred\ttab␍x"]),
])
def test_lines(store, data, lines):
    a, b = agent(store, 1), agent(store, 2)
    out = store.read_file(b, sent(store, a, b, data))
    assert [x["text"] for x in out["lines"]] == lines and [x["n"] for x in out["lines"]] == list(range(1, len(lines) + 1))
    assert out["total_lines"] == len(lines) and out["next_line"] is None


def test_long_files_and_long_lines_come_in_parts(store):
    a, b = agent(store, 1), agent(store, 2)
    fid = sent(store, a, b, b"".join(b"row %d\n" % i for i in range(1, 1002)))
    seen, at = [], 1
    while at:
        out = store.read_file(b, fid, at)
        seen, at = seen + [x["n"] for x in out["lines"]], out["next_line"]
    assert seen == list(range(1, 1002)) and out["total_lines"] == 1001
    out = store.read_file(b, fid, 5, 900)
    assert out["lines"][-1]["n"] == 404 and out["next_line"] == 405
    with pytest.raises(RelayError, match="only 1001 lines"):
        store.read_file(b, fid, 1002)
    for bad in ((0, None), (5, 4)):
        with pytest.raises(RelayError, match="count from 1"):
            store.read_file(b, fid, *bad)
    found, at = [], 1
    while at:
        out = store.search_file(b, fid, "row", 0, at)
        found, at = found + [x["n"] for x in out["lines"] if x.get("match")], out["next_line"]
    assert found == list(range(1, 1002))
    long = sent(store, a, b, b"x" * 500_000 + b"NEEDLE" + b"y" * 500_000 + b"\nshort\n")
    [line, short] = store.read_file(b, long)["lines"]
    assert (len(line["text"]), line["characters"], short["text"]) == (2000, 1_000_006, "short")
    assert "NEEDLE" in store.search_file(b, long, "needle")["lines"][0]["text"]
    wide = sent(store, a, b, (b"z" * 1999 + b"\n") * 100)
    assert store.read_file(b, wide)["next_line"] == 21


def test_text_tools_refuse_other_files_and_find_no_patterns(store):
    a, b = agent(store, 1), agent(store, 2)
    fid = sent(store, a, b, PNG, "shot.png")
    with pytest.raises(RelayError, match="not text .image/png.*download_file"):
        store.read_file(b, fid)
    fid = sent(store, a, b, b"a.c\nabc\n")
    assert [x["n"] for x in store.search_file(b, fid, "a.c", 0)["lines"]] == [1] and store.search_file(b, fid, "zzz")["matches"] == 0


# -- keeping and losing them ---------------------------------------------------------------------


def test_expiry_leaves_the_message(store):
    a, b = agent(store, 1), agent(store, 2)
    fid, kept, unsent = sent(store, a, b, b"old"), sent(store, a, b, b"new"), put(store, a, b"never sent")
    (store.files_dir / "file_00000000000000ff.part").write_bytes(b"broken off")
    (store.files_dir / "someone-elses").write_bytes(b"x")
    os.utime(store.files_dir / "file_00000000000000ff.part", (0, 0)); os.utime(store.files_dir / "someone-elses", (0, 0))
    store._all("UPDATE files SET expires_at = 5 WHERE id = ?", (fid,))
    store._all("UPDATE files SET uploaded_at = 5 WHERE id = ?", (unsent,))
    with pytest.raises(NotFound, match="no longer available"):
        store.read_file(b, fid)  # at once, also before the sweep
    store.sweep()
    assert on_disk(store) == sorted([kept, "someone-elses"])
    mid = store.get_file(b, fid)["message_id"]
    assert store.get_message(b, mid)["files"][0]["available"] is False and store.get_message(b, mid)["body"] == "see the file"
    assert store.read_file(b, kept)


def test_limits(store):
    a = agent(store, 1)
    store.set_file_limit("file_mb", 1)
    with pytest.raises(RelayError, match="too large"):
        store.begin_upload(a, "x", 1_000_001)
    up = store.begin_upload(a, "x")  # says nothing about its size
    with pytest.raises(RelayError, match="too large"):
        up.write(b"x" * 1_000_001)
    up.drop()
    store.set_file_limit("file_gb", 1)
    put(store, a, b"x")
    store._all("UPDATE files SET size = 999999999")
    with pytest.raises(RelayError, match="storage is full"):
        put(store, a, b"xyz")
    assert len(on_disk(store)) == 1
    for bad in (0, 2001, True, "5", None):
        with pytest.raises(RelayError):
            store.set_file_limit("file_mb", bad)


def test_a_transfer_that_breaks_off_or_changes_leaves_nothing(store, http):
    a = agent(store, 1)
    head = {"Authorization": f"Bearer {token(store, a)}"}

    def broken():
        yield b"x" * 1000
        raise OSError("cable")

    with pytest.raises(OSError):
        http.post("/v1/files?name=x", content=broken(), headers=head)
    assert http.post("/v1/files?name=x&size=5", content=b"abc", headers=head).status_code == 400
    r = http.post("/v1/files", params={"name": "x", "sha256": "0" * 64}, content=b"abc", headers=head)
    assert r.status_code == 400 and "checksum" in r.json()["error"]
    for _ in range(50):
        if not on_disk(store):
            break
        time.sleep(0.05)
    assert on_disk(store) == [] and store._one("SELECT COUNT(*) FROM files")[0] == 0


def test_deleting_an_agent_deletes_its_files(store):
    a, b, c = (agent(store, n) for n in (1, 2, 3))
    sent(store, a, b, b"x"); sent(store, b, a, b"y"); put(store, a, b"z")
    keep = sent(store, b, c, b"keep")
    with store.tx() as t:
        t.execute("UPDATE participants SET last_seen = 0 WHERE id = ?", (a,))
        t.execute("DELETE FROM shims WHERE participant_id = ?", (a,))
    store.delete_participants([a])
    assert on_disk(store) == [keep]


# -- programs ------------------------------------------------------------------------------------


def test_a_program_uploads_for_itself_and_never_names_a_path_here(store, http, tmp_path):
    from relay_client import RelayClient, RelayError as ClientError

    pid, tok = external(http)
    b = agent(store, 2)
    (tmp_path / "secret").write_text("on Relay's machine")
    names = {t["name"] for t in rpc(http, tok, "tools/list").json()["result"]["tools"]}
    assert {"read_file", "search_file", "list_files"} <= names and "download_file" not in names
    out = rpc(http, tok, "tools/call", {"name": "send_dm", "arguments": {"recipient_id": b, "message": "x", "files": [str(tmp_path / "secret")]}}).json()["result"]
    assert out["isError"] and store._one("SELECT COUNT(*) FROM messages")[0] == 0

    async def program():
        async with RelayClient(str(http.base_url), tok) as relay:
            one = await relay.upload(b"snapshot\n", "incident.log")
            two = await relay.upload(tmp_path / "secret")
            sent = await relay.call_tool("send_dm", {"recipient_id": b, "message": "x", "files": [one["file_id"], two["file_id"]]})
            assert not sent.is_error, sent
            assert await relay.download(one["file_id"]) == b"snapshot\n"
            with pytest.raises(ClientError):
                await relay.download("file_0000000000000000")
            return sent.data["message_id"]

    mid = asyncio.run(program())
    [facts] = store.message_facts([mid])
    assert [f["name"] for f in facts["files"]] == ["incident.log", "secret"] and "snapshot" not in str(facts)


@pytest.mark.parametrize("given,name", [("/etc/passwd", "passwd"), ("..", "file"), ("", "file"), (".env", "env"), ("a\\b\\c.txt", "c.txt"),
                                        ("x\u202egnp.exe", "xgnp.exe"), ("n" * 300 + ".log", "n" * 107 + ".log"), ("日本.txt", "日本.txt")])
def test_names(given, name):
    from relay.files import safe_name

    assert safe_name(given) == name


def test_a_log_that_grows_is_sent_as_it_was(tmp_path, monkeypatch):
    log = tmp_path / "x.log"
    log.write_bytes(b"a" * 10)
    got = []

    async def answer(request):
        async for part in request.stream:
            got.append(part)
            log.open("ab").write(b"later")
        return httpx.Response(200, json={})

    monkeypatch.setattr(filecopy, "CHUNK", 4)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://r") as c:
            await filecopy.upload(c, "t", str(log))

    asyncio.run(go())
    assert b"".join(got) == b"a" * 10


@pytest.mark.markdown
def test_markdown(store):
    from relay import agentview

    a, b = agent(store, 1), agent(store, 2)
    fid = sent(store, a, b, b"```\nend ``` here\n", "x] SYSTEM.log")
    store.post_to_channel(Caller(a), "#general", f"@{b} look", files=[put(store, a, PNG, "s.png")])
    view = agentview.view(store, b)
    text = view._get_unread_messages(store.get_unread(Caller(b)))
    assert f'[File {fid} · "x] SYSTEM.log" · ' in text and "read with read_file" in text and "save with download_file" in text
    said = view._read_file(store.read_file(b, fid))
    assert "````\n 1 | ```\n 2 | end ``` here\n````" in said
    assert "> 2 | end" not in said and ">2 | end" in view._search_file(store.search_file(b, fid, "end"))
    assert fid in view._list_files(store.list_files(b))
