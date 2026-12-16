"""Reading what the agent could have written, on the runner (ADR 0004, item 2).

Everything under the sandbox directory, the working tree and a restored
conversation is data: read with size limits, regular files only, and never
through a symbolic link, at any component of the path (``O_NOFOLLOW`` alone
covers the last one only). Host code only.
"""

from __future__ import annotations

import contextlib
import io
import os
import posixpath
import shutil
import stat
import zipfile
from collections.abc import Iterator

_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = _FLAGS | os.O_DIRECTORY


def _parts(rel: str) -> list[str] | None:
    parts = rel.split("/")
    return None if not parts or any(p in ("", ".", "..") for p in parts) else parts


@contextlib.contextmanager
def open_beneath(root: str | os.PathLike[str], rel: str, *, directory: bool = False) -> Iterator[int | None]:
    """An fd on ``root/rel`` (a regular file, or with ``directory`` a directory), or None when
    any component on the way is not a plain directory, or the last one is not of that kind (a
    link, a fifo…). ``root`` itself is trusted."""
    parts = _parts(rel)
    fds: list[int] = []
    found: int | None = None
    try:
        try:
            if parts:
                fds.append(os.open(root, _DIR_FLAGS))
                for part in parts[:-1]:
                    fds.append(os.open(part, _DIR_FLAGS, dir_fd=fds[-1]))
                fds.append(os.open(parts[-1], (_DIR_FLAGS if directory else _FLAGS) | os.O_NONBLOCK, dir_fd=fds[-1]))
                mode = os.fstat(fds[-1]).st_mode
                if stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode):
                    found = fds[-1]
        except OSError:
            found = None
        yield found
    finally:
        for fd in fds:
            os.close(fd)


def _read_fd(fd: int, limit: int, partial: bool = False) -> bytes | None:
    chunks, size = [], 0
    while chunk := os.read(fd, 1 << 20):
        if size + len(chunk) > limit:
            if not partial:
                return None
            chunks.append(chunk[: limit - size])
            break
        size += len(chunk)
        chunks.append(chunk)
    return b"".join(chunks)


def read_beneath(root: str | os.PathLike[str], rel: str, limit: int, *, partial: bool = False) -> bytes | None:
    """The bytes of the regular file ``root/rel``; None when it is not one, is reached through a
    link, or is larger than ``limit`` (with ``partial``: its first ``limit`` bytes instead)."""
    with open_beneath(root, rel) as fd:
        return None if fd is None else _read_fd(fd, limit, partial)


def write_new(path: str | os.PathLike[str], data: bytes, mode: int = 0o644) -> None:
    """Create ``path`` as a new file (never through a link; the directory is the caller's)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


class Budget:
    """What a copy may still take: bytes, files."""

    def __init__(self, max_bytes: int, max_files: int) -> None:
        self.bytes, self.files = max_bytes, max_files

    def take(self, size: int) -> bool:
        if self.files <= 0 or size > self.bytes:
            return False
        self.files -= 1
        self.bytes -= size
        return True


def copy_beneath(root: str | os.PathLike[str], rel: str, dest: str | os.PathLike[str], *, file_limit: int,
                 budget: Budget, max_depth: int = 12) -> list[str]:
    """Copy the directory ``root/rel`` into ``dest`` (created): regular files and directories
    only, each file at most ``file_limit`` bytes, within ``budget``. Returns what was left out."""
    left: list[str] = []
    with open_beneath(root, rel, directory=True) as fd:
        if fd is None:
            return [rel]
        os.makedirs(dest, mode=0o700, exist_ok=True)
        _copy_dir(fd, os.fspath(dest), rel, file_limit, budget, max_depth, left)
    return left


def _copy_dir(dir_fd: int, dest: str, shown: str, file_limit: int, budget: Budget, depth: int, left: list[str]) -> None:
    with os.scandir(dir_fd) as it:
        entries = sorted(it, key=lambda e: e.name)
    for entry in entries:
        name = entry.name
        where = f"{shown}/{name}"
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            left.append(where)
            continue
        if stat.S_ISDIR(st.st_mode) and depth > 0:
            try:
                sub = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError:
                left.append(where)
                continue
            try:
                os.makedirs(os.path.join(dest, name), mode=0o700, exist_ok=True)
                _copy_dir(sub, os.path.join(dest, name), where, file_limit, budget, depth - 1, left)
            finally:
                os.close(sub)
        elif stat.S_ISREG(st.st_mode) and st.st_size <= file_limit and budget.take(st.st_size):
            try:
                fd = os.open(name, _FLAGS | os.O_NONBLOCK, dir_fd=dir_fd)
            except OSError:
                left.append(where)
                continue
            try:
                data = _read_fd(fd, file_limit) if stat.S_ISREG(os.fstat(fd).st_mode) else None
            finally:
                os.close(fd)
            if data is None:
                left.append(where)
            else:
                write_new(os.path.join(dest, name), data)
        else:
            left.append(where)


def remove(path: str | os.PathLike[str]) -> None:
    """Remove a file, a link or a whole directory, never following a link."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def extract_zip(data: bytes, dest: str | os.PathLike[str], *, max_bytes: int = 512 << 20, max_files: int = 20_000) -> list[str]:
    """Unpack a zip archive (a saved conversation) into ``dest``, which this call creates: regular
    files and directories only, no absolute path, no ``..``, within the limits. Returns what was
    left out."""
    dest = os.fspath(dest)
    os.makedirs(dest, mode=0o700, exist_ok=True)
    left: list[str] = []
    budget = Budget(max_bytes, max_files)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            mode = (info.external_attr >> 16) & 0o170000
            clean = posixpath.normpath(name.rstrip("/")) if name.rstrip("/") else ""
            parts = _parts(clean) if clean and not clean.startswith("/") else None
            if parts is None or (mode and not stat.S_ISREG(mode) and not stat.S_ISDIR(mode)):
                left.append(name)
                continue
            target = os.path.join(dest, *parts)
            if info.is_dir() or stat.S_ISDIR(mode):
                os.makedirs(target, mode=0o700, exist_ok=True)
                continue
            if not budget.take(info.file_size):
                left.append(name)
                continue
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            with archive.open(info) as member:
                content = member.read(info.file_size + 1)
            if len(content) > info.file_size or os.path.lexists(target):
                left.append(name)
                continue
            write_new(target, content, 0o600)
    return left
