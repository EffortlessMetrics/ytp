"""Native Windows process ownership checks; never substitute a mocked Job Object."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from ytp.runner import RunnerError, _spawn_process, _stop_process, run_raw

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Requires native Windows Job Objects")


def _assert_process_exited(pid: int) -> None:
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int32, ctypes.c_uint32]
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.CloseHandle.restype = ctypes.c_int32
    handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        assert ctypes.get_last_error() == 87  # PID no longer exists.
        return
    try:
        assert kernel.WaitForSingleObject(handle, 5000) == 0  # WAIT_OBJECT_0
    finally:
        kernel.CloseHandle(handle)


def _parent_program(pid_file, *, stay_alive: bool = False) -> str:
    child = textwrap.dedent(f"""
        import os,pathlib,signal,time
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
        record = pathlib.Path({str(pid_file)!r})
        pending = record.with_suffix('.pending')
        pending.write_text(str(os.getpid()))
        pending.replace(record)
        time.sleep(30)
    """)
    return textwrap.dedent(f"""
        import pathlib,signal,subprocess,sys,time
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
        subprocess.Popen([sys.executable, '-c', {child!r}])
        deadline = time.monotonic() + 5
        while not pathlib.Path({str(pid_file)!r}).exists():
            if time.monotonic() > deadline:
                raise RuntimeError('child did not start')
            time.sleep(0.01)
        if {stay_alive!r}:
            time.sleep(30)
    """)


def test_job_kills_descendant_after_leader_already_exited(tmp_path):
    pid_file = tmp_path / "child.pid"
    process, job = _spawn_process(
        [sys.executable, "-c", _parent_program(pid_file)],
        {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
    )
    assert job is not None
    try:
        assert process.wait(timeout=10) == 0
        child_pid = int(pid_file.read_text())
        _stop_process(process, job=job, grace=0.1)
        assert job.closed
        _assert_process_exited(child_pid)
        # The child inherited these pipes; EOF demonstrates no live owner was left.
        process.communicate(timeout=5)
    finally:
        job.close()
        process.wait(timeout=5)
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()


def test_job_escalates_when_parent_and_child_ignore_console_break(tmp_path):
    pid_file = tmp_path / "child.pid"
    process, job = _spawn_process(
        [sys.executable, "-c", _parent_program(pid_file, stay_alive=True)],
        {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE},
    )
    assert job is not None
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        child_pid = int(pid_file.read_text())
        started = time.monotonic()
        _stop_process(process, job=job, grace=0.1)
        assert time.monotonic() - started < 6
        _assert_process_exited(child_pid)
        process.communicate(timeout=5)
    finally:
        job.close()
        process.wait(timeout=5)
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()


def test_runner_returns_when_exited_leader_left_child_holding_pipes(tmp_path):
    pid_file = tmp_path / "child.pid"
    parent = tmp_path / "parent.py"
    parent.write_text(_parent_program(pid_file))
    # The outer deadline bounds a regression in Runner's own stream drain loop.
    harness = textwrap.dedent(f"""
        import json,sys
        from pathlib import Path
        from ytp.runner import Runner
        result = Runner((sys.executable, {str(parent)!r})).download(
            'https://example.test/fixture.mp4', Path({str(tmp_path / "download")!r}), timeout=10)
        print(json.dumps(result))
    """)
    outcome = subprocess.run(
        [sys.executable, "-c", harness], capture_output=True, text=True, timeout=20, check=True
    )
    assert json.loads(outcome.stdout)["status"] == "failed"
    _assert_process_exited(int(pid_file.read_text()))


def test_raw_completion_also_closes_descendant_job(tmp_path):
    pid_file = tmp_path / "child.pid"
    assert run_raw([sys.executable, "-c", _parent_program(pid_file)]) == 0
    _assert_process_exited(int(pid_file.read_text()))


def test_parent_death_closes_the_only_job_handle_and_stops_descendants(tmp_path):
    child_pid = tmp_path / "child.pid"
    engine_pid = tmp_path / "engine.pid"
    harness = textwrap.dedent(f"""
        import pathlib,sys
        from ytp.runner import _spawn_process
        process, owner = _spawn_process(
            [sys.executable, '-c', {_parent_program(child_pid, stay_alive=True)!r}], {{}})
        record = pathlib.Path({str(engine_pid)!r})
        pending = record.with_suffix('.pending')
        pending.write_text(str(process.pid))
        pending.replace(record)
        owner.wait()
    """)
    parent = subprocess.Popen(
        [sys.executable, "-c", harness],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        records = (engine_pid, child_pid)
        while (
            not all(path.is_file() and path.read_text().strip().isdecimal() for path in records)
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert all(path.is_file() and path.read_text().strip().isdecimal() for path in records)
        parent.kill()
        parent.wait(timeout=5)
        _assert_process_exited(int(engine_pid.read_text()))
        _assert_process_exited(int(child_pid.read_text()))
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        for pid_file in (engine_pid, child_pid):
            if pid_file.is_file():
                try:
                    os.kill(int(pid_file.read_text()), signal.SIGTERM)
                except OSError:
                    pass


def test_failed_job_assignment_never_executes_the_suspended_child(tmp_path, monkeypatch):
    from ytp.windows_job import WindowsJob

    marker = tmp_path / "must-not-exist"
    created = []
    original_popen = subprocess.Popen

    def track_process(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        created.append(process)
        return process

    def fail_assignment(self, pid):
        raise OSError("fixture assignment refusal")

    monkeypatch.setattr(subprocess, "Popen", track_process)
    monkeypatch.setattr(WindowsJob, "assign_and_resume", fail_assignment)
    with pytest.raises(RunnerError, match="assignment refusal"):
        run_raw([sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"])
    assert not marker.exists()
    assert len(created) == 1
    assert created[0].poll() is not None
