"""Files attached to messages.

A file is a copy of the bytes as they were when it was uploaded, and never changes. It belongs to one
message at most: until it is sent only its uploader can use it, and afterwards exactly those who can
read that message, checked on every request. Its ID alone gives no access. The bytes are kept beside
the database, outside anything the web server serves, under Relay's own names. They go away after a
while (`expires_at`), and the message then says so.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .config import OPERATOR

PER_MESSAGE = 10
UNSENT_FOR = 86400.0          # an upload that never became part of a message
DISK_SPARE = 2_000_000_000    # never fill the disk further than this
LIMITS = {"file_mb": (100, 1, 2000), "file_days": (90, 1, 3650), "file_gb": (20, 1, 2000)}  # default, lowest, highest
READ_LINES, READ_CHARS, LINE_CHARS = 400, 40_000, 2_000  # one read_file answer
MATCHES, CONTEXT = 50, 10                                 # one search_file answer
_ID = re.compile(r"file_[0-9a-f]{16}")
_IMAGES = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"), (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))
# Control characters would garble a terminal or hide text, so they show as their symbols (␛).
_VISIBLE = {i: 0x2400 + i for i in range(32) if i != 9} | {127: 0x2421} | dict.fromkeys((*range(0x202A, 0x202F), *range(0x2066, 0x206A)), 0xFFFD)


def safe_name(name: Any) -> str:
    """The last part of a path, without anything that could be misread in a path, a header or a line of text."""
    name = re.split(r"[/\\]", str(name or ""))[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '<>:"|?*`').strip().lstrip(".").strip()
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[:110 - len(ext)]}.{ext}" if dot and len(ext) <= 10 else name[:120]
    return name or "file"


def kind_of(head: bytes, name: str) -> tuple[str, bool]:
    """The media type and whether it is text, from the first bytes; only then from the name."""
    for magic, kind in _IMAGES:
        if head.startswith(magic):
            return kind, False
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp", False
    text = b"\0" not in head and head.decode("utf-8", "replace").count("\ufffd") <= len(head) / 20
    guess = mimetypes.guess_type(name)[0] or ""
    if text:
        return guess if guess.startswith("text/") or guess in ("application/json", "application/xml", "image/svg+xml") else "text/plain", True
    return guess if guess and not guess.startswith(("text/", "image/")) else "application/octet-stream", False


def size_words(n: int) -> str:
    for unit, step in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= step:
            return f"{n / step:.1f} {unit}"
    return f"{n} bytes"


def _lines(path: Path) -> Iterator[tuple[int, str]]:
    """Every line with its number from 1, the last one also without a line ending. Only \\n ends a line."""
    with open(path, "rb") as f:
        for n, raw in enumerate(f, 1):
            yield n, raw.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8", "replace")


def _shown(n: int, text: str, at: int = 0) -> dict[str, Any]:
    """One line of an answer, cut around `at` if it is very long."""
    if len(text) <= LINE_CHARS:
        return {"n": n, "text": text.translate(_VISIBLE)}
    start = max(0, min(at - LINE_CHARS // 4, len(text) - LINE_CHARS))
    return {"n": n, "text": text[start:start + LINE_CHARS].translate(_VISIBLE), "from_character": start + 1, "characters": len(text)}


class Upload:
    """One file on its way in: `write` the bytes, then `Store.finish_upload`, or `drop`."""

    def __init__(self, folder: Path, uploader: str, name: str, limit: int):
        self.id = f"file_{secrets.token_hex(8)}"
        self.uploader, self.name, self.limit = uploader, safe_name(name), limit
        self.path = folder / f"{self.id}.part"
        self.file = open(self.path, "xb")
        self.hash, self.size, self.head = hashlib.sha256(), 0, b""

    def write(self, data: bytes) -> None:
        self.size += len(data)
        if self.size > self.limit:
            raise too_large(self.limit)
        if len(self.head) < 65536:
            self.head += data[:65536 - len(self.head)]
        self.hash.update(data)
        self.file.write(data)

    def drop(self) -> None:
        self.file.close()
        self.path.unlink(missing_ok=True)


def too_large(limit: int) -> Exception:
    from .store import RelayError

    return RelayError(f"the file is too large; at most {size_words(limit)} each. Send the part that matters")


class FilesMixin:
    """On Store."""

    # -- where and how much -----------------------------------------------------------------------

    @property
    def files_dir(self) -> Path:
        if getattr(self, "_files_dir", None) is None:
            if self.db.path is None:  # a database in memory
                self._files_tmp = tempfile.TemporaryDirectory(prefix="relay-files-")
                self._files_dir = Path(self._files_tmp.name)
            else:
                folder = self.db.path.parent / "files"
                folder.mkdir(mode=0o700, exist_ok=True)
                self._files_dir = folder  # only now: another upload may be asking at the same time
        return self._files_dir

    def file_limits(self) -> dict[str, int]:
        saved = {r["key"]: json.loads(r["value"]) for r in self._all("SELECT key, value FROM settings WHERE key LIKE 'file_%'")}
        return {k: saved.get(k, d[0]) for k, d in LIMITS.items()}

    def set_file_limit(self, key: str, value: Any) -> dict[str, int]:
        """`file_days` holds for files uploaded from now on; the others keep the date they have."""
        from .store import RelayError

        _, low, high = LIMITS[key]
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise RelayError(f"between {low} and {high}")
        with self.tx() as c:
            c.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT DO UPDATE SET value = excluded.value", (key, json.dumps(value)))
        return self.file_limits()

    def files_used(self) -> int:
        return self._one("SELECT COALESCE(SUM(size), 0) FROM files WHERE gone_at IS NULL")[0]

    def _check_room(self, size: int) -> None:
        from .store import RelayError

        limits = self.file_limits()
        if size > limits["file_mb"] * 1_000_000:
            raise too_large(limits["file_mb"] * 1_000_000)
        if self.files_used() + size > limits["file_gb"] * 1_000_000_000:
            raise RelayError(f"Relay's file storage is full ({limits['file_gb']} GB). Older files go away on their own, and {OPERATOR} can allow more in Relay's settings")
        if shutil.disk_usage(self.files_dir).free - size < DISK_SPARE:
            raise RelayError(f"the disk on Relay's machine is nearly full, so it takes no files; tell {OPERATOR}")

    # -- uploading and attaching ------------------------------------------------------------------

    def begin_upload(self, uploader: str, name: str, size: int | None = None) -> Upload:
        self._check_room(size or 0)
        return Upload(self.files_dir, uploader, name, self.file_limits()["file_mb"] * 1_000_000)

    def finish_upload(self, up: Upload, sha256: str | None = None) -> dict[str, Any]:
        from .store import RelayError

        try:
            up.file.close()
            digest = up.hash.hexdigest()
            if sha256 and sha256.lower() != digest:
                raise RelayError("the file didn't arrive as it was sent (its checksum differs); try again")
            media, text = kind_of(up.head, up.name)
            now = time.time()
            with self.db.lock:
                self._check_room(up.size)
                up.path.rename(self.files_dir / up.id)
                with self.tx() as c:
                    c.execute("INSERT INTO files (id, uploader_id, name, size, media_type, is_text, sha256, uploaded_at, expires_at)"
                              " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (up.id, up.uploader, up.name, up.size, media, int(text), digest, now,
                                                                       now + self.file_limits()["file_days"] * 86400))
                    return self._file_dict(c.execute("SELECT * FROM files WHERE id = ?", (up.id,)).fetchone())
        except BaseException:
            up.drop()
            raise

    def _attach_files(self, c: Any, sender: str, message_id: int, ids: list[str]) -> None:
        from .store import NotFound, RelayError

        ids = list(dict.fromkeys(ids))
        if len(ids) > PER_MESSAGE:
            raise RelayError(f"at most {PER_MESSAGE} files in one message")
        for n, fid in enumerate(ids):
            r = c.execute("SELECT * FROM files WHERE id = ? AND uploader_id = ?", (fid, sender)).fetchone()
            if r is None or r["gone_at"] is not None:
                raise NotFound(f"you have no uploaded file {str(fid)[:80]!r}")
            if r["message_id"] is not None:
                raise RelayError(f"{r['name']} was already sent with message {r['message_id']}. Upload it again to send it somewhere else")
            c.execute("UPDATE files SET message_id = ?, position = ? WHERE id = ?", (message_id, n, fid))

    # -- finding ----------------------------------------------------------------------------------

    @staticmethod
    def _file_dict(r: Any) -> dict[str, Any]:
        gone = r["gone_at"] is not None or r["expires_at"] < time.time()
        return {"file_id": r["id"], "name": r["name"], "size": r["size"], "media_type": r["media_type"], "text": bool(r["is_text"]),
                "image": r["media_type"] in ("image/png", "image/jpeg", "image/gif", "image/webp"), "sha256": r["sha256"], "uploader_id": r["uploader_id"],
                "uploaded_at": r["uploaded_at"], "expires_at": r["expires_at"], "message_id": r["message_id"], "available": not gone}

    def files_of(self, message_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        out: dict[int, list[dict[str, Any]]] = {}
        for i in range(0, len(message_ids), 500):
            some = message_ids[i:i + 500]
            for r in self._all(f"SELECT * FROM files WHERE message_id IN ({','.join('?' * len(some))}) ORDER BY message_id, position", tuple(some)):
                out.setdefault(r["message_id"], []).append(self._file_dict(r))
        return out

    def get_file(self, viewer: str, file_id: str) -> dict[str, Any]:
        """Its details, if the viewer may have it now. Anything else looks like a file that doesn't exist."""
        from .store import NotFound

        none = NotFound(f"no file {str(file_id)[:80]!r}")
        with self.tx() as c:
            r = c.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
            if r is None:
                raise none
            if r["message_id"] is None:
                if r["uploader_id"] != viewer:
                    raise none
            else:
                try:
                    self._visible_message(c, viewer, r["message_id"])
                except NotFound:
                    raise none from None
            return self._file_dict(r)

    def open_file(self, viewer: str, file_id: str, text: bool = False) -> tuple[dict[str, Any], Path]:
        from . import agentview
        from .store import NotFound, RelayError

        f = self.get_file(viewer, file_id)
        path = self.files_dir / f["file_id"]
        if not f["available"] or not path.exists():
            raise NotFound(f"{f['name']} is no longer available. Relay keeps files for a limited time; ask whoever sent it if you still need it")
        if text and not f["text"]:
            me = self._one("SELECT harness FROM participants WHERE id = ?", (viewer,))
            raise RelayError(f"{f['name']} is not text ({f['media_type']}). " + agentview.tools("Save it with {tool:download_file} and open it there", me["harness"]))
        return f, path

    def list_files(self, viewer: str, where: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        """Files sent where the viewer can read, newest first."""
        with self.tx() as c:
            if where and where.startswith("#"):
                cids = [self._channel_row(c, where)["id"]]
                self._require(c, viewer, "channel.view", cids[0], what=f"reading {where}")
            elif where:
                other = self._named(where) if where.startswith("@") else where
                cid = self._dm(c, viewer, other, create=False)
                cids = [cid] if cid is not None else []
            else:
                cids = [r["conversation_id"] for r in c.execute("SELECT conversation_id FROM conversation_members WHERE participant_id = ?"
                                                                " AND conversation_id IN (SELECT id FROM conversations WHERE kind = 'dm')", (viewer,))]
                cids += [r["id"] for r in c.execute("SELECT id FROM conversations WHERE kind = 'channel'").fetchall()
                         if self._allowed(c, viewer, "channel.view", r["id"])]
            rows = c.execute(f"SELECT f.*, conv.kind AS conv_kind, conv.name AS conv_name FROM files f JOIN messages m ON m.id = f.message_id"
                             f" JOIN conversations conv ON conv.id = m.conversation_id WHERE m.conversation_id IN ({','.join('?' * len(cids))})"
                             " ORDER BY f.message_id DESC, f.position LIMIT ?", (*cids, max(1, min(int(limit), 200)))).fetchall()
            return [{**self._file_dict(r), "channel": f"#{r['conv_name']}" if r["conv_kind"] == "channel" else None} for r in rows]

    # -- reading text -----------------------------------------------------------------------------

    def read_file(self, viewer: str, file_id: str, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        """Lines `start_line` to `end_line`, both included. `next_line` says where to go on if there is more."""
        from .store import RelayError

        f, path = self.open_file(viewer, file_id, text=True)
        if start_line < 1 or (end_line is not None and end_line < start_line):
            raise RelayError("lines count from 1, and end_line can't come before start_line")
        last = min(end_line or start_line + READ_LINES - 1, start_line + READ_LINES - 1)
        lines: list[dict[str, Any]] = []
        chars = n = 0
        more = False
        for n, text in _lines(path):
            if n < start_line:
                continue
            if n > last:
                more = True
                break
            line = _shown(n, text)
            if lines and chars + len(line["text"]) > READ_CHARS:
                more = True
                break
            chars += len(line["text"])
            lines.append(line)
        if not lines and not (n == 0 and start_line == 1):
            raise RelayError(f"{f['name']} has only {n} line{'s' if n != 1 else ''}")
        # `next_line` is null at the end of the file, and also once everything asked for is here.
        cut = more and (end_line is None or lines[-1]["n"] < end_line)
        return {"file": f, "lines": lines, "next_line": lines[-1]["n"] + 1 if cut else None, "total_lines": None if more else n}

    def search_file(self, viewer: str, file_id: str, text: str, context: int = 2, start_line: int = 1) -> dict[str, Any]:
        """Lines with `text` in them, whatever its case, with some lines around each."""
        from .store import RelayError

        f, path = self.open_file(viewer, file_id, text=True)
        needle = str(text or "").lower()
        if not needle:
            raise RelayError("text is empty")
        context = max(0, min(int(context), CONTEXT))
        lines: list[dict[str, Any]] = []
        before: list[tuple[int, str]] = []
        after = matches = chars = 0
        for n, line in _lines(path):
            if n < start_line:
                continue
            at = line.lower().find(needle)
            if at >= 0 and (matches >= MATCHES or chars > READ_CHARS):
                return {"file": f, "text": text, "lines": lines, "matches": matches, "next_line": n}
            if at >= 0:
                new = [*(_shown(*b) for b in before), {**_shown(n, line, at), "match": True}]
                before, after, matches = [], context, matches + 1
            elif after:
                new, after = [_shown(n, line)], after - 1
            else:
                new = []
                before = [*before, (n, line)][-context:] if context else []
            lines += new
            chars += sum(len(x["text"]) for x in new)
        return {"file": f, "text": text, "lines": lines, "matches": matches, "next_line": None}

    # -- cleaning up ------------------------------------------------------------------------------

    def expire_files(self) -> int:
        """Deletes the bytes of expired files, uploads nobody sent, and leftovers of broken uploads."""
        now = time.time()
        with self.tx() as c:
            old = [r["id"] for r in c.execute("SELECT id FROM files WHERE gone_at IS NULL AND expires_at < ?", (now,))]
            c.executemany("UPDATE files SET gone_at = ? WHERE id = ?", [(now, i) for i in old])
            unsent = [r["id"] for r in c.execute("SELECT id FROM files WHERE message_id IS NULL AND uploaded_at < ?", (now - UNSENT_FOR,))]
            c.executemany("DELETE FROM files WHERE id = ?", [(i,) for i in unsent])
            known = {r["id"] for r in c.execute("SELECT id FROM files WHERE gone_at IS NULL")}
        for path in self.files_dir.iterdir():
            fid, _, part = path.name.partition(".")
            if not _ID.fullmatch(fid) or part not in ("", "part") or (fid in known and not part):
                continue
            try:
                if fid in old or fid in unsent or path.stat().st_mtime < now - UNSENT_FOR:
                    path.unlink()
            except OSError:  # try again next time
                pass
        return len(old) + len(unsent)
