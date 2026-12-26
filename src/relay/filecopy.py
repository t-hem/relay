"""Files between Relay and the machine an agent runs on, for the shim: the bytes never pass through the model.

An agent names a file it wants to send, or a place to save one. Everything else is Relay's (files.py)."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

from .files import safe_name

CHUNK = 1 << 20
TIMEOUT = httpx.Timeout(10, read=120, write=120)


class CopyError(Exception):
    """Written for the model."""


def _absolute(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise CopyError(f"{path} is not an absolute path")
    return p


def _open(path: str) -> tuple[int, int]:
    """The descriptor and the size now. What is added to the file later isn't sent, and a rotated log stays the one it was."""
    p = _absolute(path)
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)  # non-blocking: opening a pipe would wait for its writer
    except OSError as e:
        raise CopyError(f"{path} can't be read ({e.strerror})") from e
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        os.close(fd)
        raise CopyError(f"{path} is not a file")
    return fd, info.st_size


async def upload(http: httpx.AsyncClient, token: str, path: str, base: str = "/v1/files") -> httpx.Response:
    fd, size = _open(path)
    try:
        async def body() -> AsyncIterator[bytes]:
            at = 0
            while at < size and (data := await asyncio.to_thread(os.pread, fd, min(CHUNK, size - at), at)):
                at += len(data)
                yield data

        return await http.post(base, params={"name": Path(path).name, "size": size}, content=body(), timeout=TIMEOUT,
                               headers={"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"})
    finally:
        os.close(fd)


def target(path: str, name: str, overwrite: bool) -> Path:
    """Where to save it: a folder takes the file's own name."""
    p = _absolute(path)
    if p.is_dir():
        p = p / safe_name(name)
    if not p.parent.is_dir():
        raise CopyError(f"there is no folder {p.parent}")
    if p.is_dir() or (p.exists() and not p.is_file()):
        raise CopyError(f"{p} exists and is not a file")
    if (p.exists() or p.is_symlink()) and not overwrite:
        raise CopyError(f"{p} exists already. Choose another path, or set overwrite if it may be replaced")
    return p


async def save(http: httpx.AsyncClient, token: str, meta: dict[str, Any], path: str, overwrite: bool = False) -> Path:
    """Writes it beside its place first, so a broken transfer leaves nothing there."""
    dest = target(path, meta["name"], overwrite)
    try:
        fd, part = tempfile.mkstemp(prefix=f".{dest.name[:80]}.", suffix=".part", dir=dest.parent)
    except OSError as e:
        raise CopyError(f"{dest.parent} can't be written to ({e.strerror})") from e
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as out:
            async with http.stream("GET", f"/v1/files/{meta['file_id']}/content", timeout=TIMEOUT,
                                   headers={"Authorization": f"Bearer {token}"}) as r:
                if r.is_error:
                    raise CopyError("Relay no longer has it for you")
                async for data in r.aiter_raw(CHUNK):
                    digest.update(data)
                    await asyncio.to_thread(out.write, data)
        if digest.hexdigest() != meta["sha256"]:
            raise CopyError("it didn't arrive complete, so nothing was saved; try again")
        os.chmod(part, 0o644 & ~_umask())
        if overwrite:
            os.replace(part, dest)
        else:
            os.link(part, dest)  # fails if something appeared there meanwhile
            os.unlink(part)
        return dest
    except BaseException as e:
        Path(part).unlink(missing_ok=True)
        if isinstance(e, FileExistsError):
            raise CopyError(f"{dest} exists already") from e
        if isinstance(e, OSError):
            raise CopyError(f"{dest} can't be written ({e.strerror})") from e
        raise


def _umask() -> int:
    mask = os.umask(0)
    os.umask(mask)
    return mask
