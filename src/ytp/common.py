"""Small filesystem and display primitives shared by the command paths."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class YTPError(Exception):
    """An actionable user-facing failure."""


class LockError(YTPError):
    pass


_LOCK_DESCRIPTORS: set[int] = set()
_LOCK_REGISTRY = threading.Lock()


def duplicate_lock_descriptors() -> tuple[int, ...]:
    """Lease currently held POSIX locks to an owned child supervisor.

    ``flock`` belongs to the shared open file description. Duplicating it before
    spawning leaves no interval in which parent death can release exclusivity
    while the supervised writer is still alive.
    """
    if os.name == "nt":
        return ()
    duplicates: list[int] = []
    try:
        with _LOCK_REGISTRY:
            for descriptor in _LOCK_DESCRIPTORS:
                duplicates.append(os.dup(descriptor))
    except BaseException:
        for descriptor in duplicates:
            os.close(descriptor)
        raise
    return tuple(duplicates)


class FileLock:
    """An OS-held advisory lock, optionally leased to a POSIX writer supervisor.

    The lock file remains in place. Removing it would let two processes lock different
    inodes under the same pathname. Only cooperating YTP processes honor this lock.
    """

    def __init__(self, path: Path, timeout: float = 0):
        self.path = Path(path)
        self.timeout = timeout
        self._file = None
        self._depth = 0

    def __enter__(self) -> FileLock:
        if self._depth:
            self._depth += 1
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise LockError(f"Lock file must not be a symbolic link: {self.path}")
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(self.path, flags, 0o600)
        except OSError as error:
            raise LockError(f"Cannot open lock file {self.path}: {error}") from error
        self._file = os.fdopen(descriptor, "a+b")
        opened = os.fstat(self._file.fileno())
        linked = self.path.lstat()
        if (
            not stat.S_ISREG(opened.st_mode)
            or stat.S_ISLNK(linked.st_mode)
            or (opened.st_dev, opened.st_ino) != (linked.st_dev, linked.st_ino)
        ):
            self._file.close()
            self._file = None
            raise LockError(f"Lock file is not a stable regular file: {self.path}")
        if opened.st_size == 0:
            self._file.write(b"\0")
            self._file.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._file.seek(0)
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with _LOCK_REGISTRY:
                        _LOCK_DESCRIPTORS.add(self._file.fileno())
                self._depth = 1
                return self
            except OSError as error:
                if time.monotonic() >= deadline:
                    self._file.close()
                    self._file = None
                    raise LockError(f"Another YTP operation holds {self.path}") from error
                time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def __exit__(self, *_: object) -> None:
        self._depth -= 1
        if self._depth:
            return
        if self._file is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    self._file.seek(0)
                    msvcrt.locking(self._file.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                with _LOCK_REGISTRY:
                    _LOCK_DESCRIPTORS.discard(self._file.fileno())
                    # Explicit LOCK_UN would also unlock a supervisor's lease.
                    # Closing releases the lock only after its last owner exits.
                    self._file.close()
                self._file = None


def _native_rename_noreplace(source: Path, target: Path) -> bool:
    """Try the platform's exclusive rename; False means it is unsupported."""
    if sys.platform not in {"linux", "darwin"}:
        return False
    library = ctypes.CDLL(None, use_errno=True)
    symbol = "renameat2" if sys.platform == "linux" else "renamex_np"
    try:
        rename = getattr(library, symbol)
    except AttributeError:
        return False
    rename.restype = ctypes.c_int
    if sys.platform == "linux":
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        # Linux AT_FDCWD and RENAME_NOREPLACE. Do not use architecture-specific
        # syscall numbers when an older libc does not expose this function.
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
        unsupported = {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}
    else:
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(target), 4)  # Darwin RENAME_EXCL
        unsupported = {errno.ENOSYS, errno.ENOTSUP}
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code in unsupported:
        return False
    raise OSError(code, os.strerror(code), str(target))


def _publish_noreplace(source: Path, target: Path) -> None:
    """Publish complete staged bytes without replacing any existing entry."""
    if os.name == "nt":
        os.rename(source, target)  # Windows rename refuses an existing target.
    elif not _native_rename_noreplace(source, target):
        # The link is the atomic publication. Unsupported filesystems fail
        # closed; a check followed by replace would restore the overwrite race.
        os.link(source, target)
        source.unlink()


def atomic_json(path: Path, data: object, *, overwrite: bool = True) -> None:
    """Publish JSON using a flushed temporary file in the same directory.

    State updates replace by default. With overwrite=False, an existing target
    raises FileExistsError, including one created during serialization.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        if overwrite:
            os.replace(name, path)
        else:
            _publish_noreplace(Path(name), path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path: Path, default: Any = None) -> Any:
    path = Path(path)
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise YTPError(f"JSON file is not a regular file: {path}")
        # State may be replaced after stat. Nonblocking open and a descriptor
        # check reject a replacement FIFO before reading or waiting for a writer.
        # Ordinary symlinks to regular files retain their existing behavior.
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise YTPError(f"JSON file is not a regular file: {path}")
            with os.fdopen(descriptor, encoding="utf-8", closefd=False) as file:
                return json.load(file)
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        return default
    except (ValueError, UnicodeError, RecursionError) as error:
        raise YTPError(f"Invalid JSON in {path}: {error}") from error


def safe_relative(root: Path, path: Path | str) -> Path:
    """Return a relative path after resolving traversal and existing symlinks."""
    base = Path(root).resolve()
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return candidate.resolve().relative_to(base)
    except ValueError as error:
        raise YTPError(f"Artifact path escapes archive root: {candidate}") from error


_ANSI = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_URL = re.compile(r"https?://[^\s<>\"']+")
_SECRET = re.compile(r"(?i)(authorization|cookie|password|token|po_token)(\s*[:=]\s*)[^\s,;&#]+")
_HEADERS = re.compile(
    r"(?im)\b(authorization|proxy-authorization|cookie|set-cookie)(\s*:\s*)[^\r\n]+"
)


def sanitize_text(text: str) -> str:
    return _CONTROLS.sub("", _ANSI.sub("", str(text)))


def redact(text: str) -> str:
    """Best-effort diagnostic redaction; raw output is never persisted by default."""

    def clean(match: re.Match[str]) -> str:
        value = match.group(0)
        try:
            parts = urlsplit(value)
            hostname = parts.hostname or ""
            if parts.port:
                hostname += f":{parts.port}"
            query = urlencode(
                [
                    (key, val if key in {"v", "list", "index"} else "[redacted]")
                    for key, val in parse_qsl(parts.query, keep_blank_values=True)
                ]
            )
            return urlunsplit((parts.scheme, hostname, parts.path, query, ""))
        except ValueError:
            return "[redacted URL]"

    text = _HEADERS.sub(r"\1\2[redacted]", sanitize_text(text))
    return _SECRET.sub(r"\1\2[redacted]", _URL.sub(clean, text))
