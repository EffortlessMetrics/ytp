from __future__ import annotations

import subprocess
import sys

import pytest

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
    path.write_text("invalid")
    with pytest.raises(YTPError, match="Invalid JSON"):
        read_json(path)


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
