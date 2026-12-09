from __future__ import annotations

import ctypes
import errno
import subprocess
import sys
from types import SimpleNamespace

import pytest

from ytp import common
from ytp.common import (
    FileLock,
    YTPError,
    atomic_json,
    read_json,
    redact,
    safe_relative,
    sanitize_text,
)


def test_lock_is_exclusive_between_processes_and_released_on_exit(tmp_path):
    path = tmp_path / "lock"
    script = "from pathlib import Path; from ytp.common import FileLock; import sys; "
    script += "\nwith FileLock(Path(sys.argv[1])): print('acquired')\n"
    with FileLock(path):
        blocked = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True)
        assert blocked.returncode != 0
        assert b"Another YTP operation" in blocked.stderr
    acquired = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True)
    assert acquired.returncode == 0
    assert b"acquired" in acquired.stdout


def test_atomic_state_readback_and_invalid_json(tmp_path):
    path = tmp_path / "state.json"
    atomic_json(path, {"version": 1, "title": "Unicode \u2603"})
    assert read_json(path)["title"] == "Unicode \u2603"
    assert not list(tmp_path.glob(".state.json.*"))
    atomic_json(path, {"version": 2})
    assert read_json(path) == {"version": 2}
    path.write_text("invalid")
    with pytest.raises(YTPError, match="Invalid JSON"):
        read_json(path)


@pytest.mark.parametrize("fallback", [False, True])
def test_atomic_json_exclusive_publication_and_collision(tmp_path, monkeypatch, fallback):
    if fallback:
        # Exercise the real hardlink path, including its no-replace behavior.
        monkeypatch.setattr(common, "_native_rename_noreplace", lambda *_: False)
        if common.os.name == "nt":
            pytest.skip("Windows uses native no-replace rename")
    path = tmp_path / "metadata.json"
    content = {"id": "fixture", "description": "Complete sanitized metadata \u2603"}
    atomic_json(path, content, overwrite=False)
    assert read_json(path) == content
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        atomic_json(path, {"id": "replacement"}, overwrite=False)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".metadata.json.*"))


@pytest.mark.parametrize("kind", ["directory", "dangling_symlink"])
def test_atomic_json_exclusive_publication_preserves_other_entries(tmp_path, kind):
    path = tmp_path / "metadata.json"
    if kind == "directory":
        path.mkdir()
    else:
        try:
            path.symlink_to(tmp_path / "absent")
        except OSError:
            pytest.skip("symlinks unavailable")
    with pytest.raises(FileExistsError):
        atomic_json(path, {"id": "fixture"}, overwrite=False)
    assert path.is_dir() if kind == "directory" else path.is_symlink()
    assert not (tmp_path / "absent").exists()
    assert not list(tmp_path.glob(".metadata.json.*"))


def test_atomic_json_exclusive_publication_fails_closed_without_supported_primitive(
    tmp_path, monkeypatch
):
    if common.os.name == "nt":
        pytest.skip("Windows uses native no-replace rename")
    monkeypatch.setattr(common, "_native_rename_noreplace", lambda *_: False)

    def unsupported(*_):
        raise OSError(errno.ENOTSUP, "Hard links are unsupported")

    def replace_forbidden(*_):
        pytest.fail("exclusive publication must never replace the target")

    monkeypatch.setattr(common.os, "link", unsupported)
    monkeypatch.setattr(common.os, "replace", replace_forbidden)
    path = tmp_path / "metadata.json"
    with pytest.raises(OSError, match="Hard links are unsupported"):
        atomic_json(path, {"id": "fixture"}, overwrite=False)
    assert not path.exists()
    assert not list(tmp_path.glob(".metadata.json.*"))


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_missing_native_exclusive_rename_allows_hardlink_fallback(monkeypatch, tmp_path, platform):
    monkeypatch.setattr(common.sys, "platform", platform)
    monkeypatch.setattr(common.ctypes, "CDLL", lambda *_args, **_kwargs: SimpleNamespace())
    assert not common._native_rename_noreplace(tmp_path / "source", tmp_path / "target")


@pytest.mark.parametrize(
    "platform,code,fallback",
    [
        ("linux", errno.ENOSYS, True),
        ("linux", errno.EINVAL, True),
        ("linux", errno.EOPNOTSUPP, True),
        ("linux", errno.EEXIST, False),
        ("linux", errno.EACCES, False),
        ("darwin", errno.ENOTSUP, True),
        ("darwin", errno.EINVAL, False),
        ("darwin", errno.EEXIST, False),
        ("darwin", errno.EACCES, False),
    ],
)
def test_native_exclusive_rename_falls_back_only_when_unsupported(
    monkeypatch, tmp_path, platform, code, fallback
):
    def unavailable(*_):
        ctypes.set_errno(code)
        return -1

    monkeypatch.setattr(common.sys, "platform", platform)
    monkeypatch.setattr(
        common.ctypes,
        "CDLL",
        lambda *_args, **_kwargs: SimpleNamespace(renameat2=unavailable, renamex_np=unavailable),
    )
    if fallback:
        assert not common._native_rename_noreplace(tmp_path / "source", tmp_path / "target")
    else:
        with pytest.raises(OSError) as error:
            common._native_rename_noreplace(tmp_path / "source", tmp_path / "target")
        assert error.value.errno == code


def test_lock_never_modifies_a_symlink_target(tmp_path):
    target = tmp_path / "important-file"
    target.write_bytes(b"")
    lock = tmp_path / "lock"
    try:
        lock.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable")
    with pytest.raises(YTPError, match="symbolic link"):
        with FileLock(lock):
            pytest.fail("must not acquire a linked lock")
    assert target.read_bytes() == b""


def test_path_containment_includes_symlinks(tmp_path):
    root = tmp_path / "archive"
    root.mkdir()
    assert safe_relative(root, "year/file.mp4").as_posix() == "year/file.mp4"
    with pytest.raises(YTPError):
        safe_relative(root, "../outside")
    try:
        (root / "link").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(YTPError):
        safe_relative(root, "link/outside.mp4")


def test_display_sanitization_and_diagnostic_redaction():
    value = "\x1b]8;;https://evil.test\x07link\x1b]8;;\x07 \x1b[31mtitle\x1b[0m"
    assert sanitize_text(value) == "link title"
    value = "https://user:secret@example.test/file?token=abc&v=video#fragment cookie=private"
    result = redact(value)
    assert all(secret not in result for secret in ("secret", "abc", "private", "fragment"))
    assert "v=video" in result
    assert "bearer-secret" not in redact("Authorization: Bearer bearer-secret")
    assert "second-secret" not in redact("Cookie: first=private; second=second-secret")
