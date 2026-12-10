"""Local JSON state must fail usefully instead of waiting on nonregular inputs."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ytp import common
from ytp.common import YTPError, read_json


def test_json_missing_file_default_and_regular_symlink_are_preserved(tmp_path):
    path = tmp_path / "state.json"
    default = {"missing": True}
    assert read_json(path, default) is default
    assert not path.exists()
    link = tmp_path / "reference.json"
    try:
        link.symlink_to(path)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert read_json(link, default) is default
    path.write_text('{"title": "Unicode ☃"}', encoding="utf-8")
    assert read_json(link, default) == {"title": "Unicode ☃"}


def test_json_directory_has_actionable_error(tmp_path):
    with pytest.raises(YTPError, match="not a regular file"):
        read_json(tmp_path)


@pytest.mark.parametrize("payload", [b"{", b"\xff", None], ids=["syntax", "utf8", "nesting_limit"])
def test_invalid_json_keeps_diagnostic_and_closes_descriptor(tmp_path, monkeypatch, payload):
    path = tmp_path / "state.json"
    path.write_bytes(payload if payload is not None else b"{}")
    if payload is None:
        # Parser nesting limits differ by runtime build and available stack.
        # Inject that boundary without requiring valid JSON to fail everywhere.
        def exhausted_nesting(_stream):
            raise RecursionError("JSON nesting exhausted the parser's recursion budget")

        monkeypatch.setattr(common.json, "load", exhausted_nesting)
    original_open = os.open
    descriptors = []

    def observe_open(candidate, *args, **kwargs):
        descriptor = original_open(candidate, *args, **kwargs)
        if Path(candidate) == path:
            descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr(common.os, "open", observe_open)
    with pytest.raises(YTPError, match="Invalid JSON"):
        read_json(path)
    assert len(descriptors) == 1
    with pytest.raises(OSError) as error:
        os.fstat(descriptors[0])
    assert error.value.errno == errno.EBADF


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO input boundary")
@pytest.mark.parametrize("command", [["engine", "status"], ["doctor"]])
def test_engine_state_fifo_produces_structured_error_without_waiting(tmp_path, command):
    config = tmp_path / "config.toml"
    config.write_text("")
    data = tmp_path / "data"
    state = data / "engine" / "state.json"
    state.parent.mkdir(parents=True)
    os.mkfifo(state)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ytp",
            *command,
            "--config",
            str(config),
            "--data-dir",
            str(data),
            "--offline",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert "Cannot read engine state" in payload["error"]
    assert "not a regular file" in payload["error"]
    assert not result.stderr
    assert state.is_fifo()
    assert not (state.parent / "engine.lock").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX replacement FIFO input boundary")
def test_replacement_fifo_is_rejected_before_a_read_can_block(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{}")
    # Exercise the check/open gap in a bounded child. Both opening interfaces
    # are intercepted so the same fixture reproduces the former Path.open hang.
    program = """
import json, os, sys
from pathlib import Path
from ytp.common import YTPError, read_json
path = Path(sys.argv[1])
original_path_open, original_os_open = Path.open, os.open
replaced = False
def replace(candidate):
    global replaced
    if not replaced and Path(candidate) == path:
        path.unlink()
        os.mkfifo(path)
        replaced = True
def path_open(candidate, *args, **kwargs):
    replace(candidate)
    return original_path_open(candidate, *args, **kwargs)
def os_open(candidate, *args, **kwargs):
    replace(candidate)
    return original_os_open(candidate, *args, **kwargs)
Path.open, os.open = path_open, os_open
try:
    read_json(path)
except YTPError as error:
    print(json.dumps({'error': str(error), 'fifo_preserved': path.is_fifo()}))
else:
    raise AssertionError('replacement FIFO was accepted')
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )
    payload = json.loads(result.stdout)
    assert "not a regular file" in payload["error"]
    assert payload["fifo_preserved"]
    assert not result.stderr
