"""Bounded production-process checks for parent death and surviving descendants."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from ytp.archive import Archive
from ytp.common import FileLock, LockError
from ytp.engine import EngineError, _run
from ytp.processes import ProcessError, ProcessOwner, run_capture, spawn_owned
from ytp.runner import Runner, RunnerError

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX supervisor and flock qualification")


def wait_until(predicate, seconds=8):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("Fixture did not reach its expected state")
        time.sleep(0.02)


def is_running(pid):
    if sys.platform.startswith("linux"):
        stat = Path(f"/proc/{pid}/stat")
        try:
            if stat.read_text().split()[2] == "Z":
                return False
        except FileNotFoundError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill_fixture_group(pid_file):
    # IDs originate only from this test's own child; never enumerate unrelated jobs.
    if pid_file.is_file():
        try:
            os.killpg(int(pid_file.read_text()), signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.parametrize("termination", [signal.SIGTERM, signal.SIGKILL])
def test_parent_death_keeps_archive_and_destination_locked_until_writers_stop(
    tmp_path, termination
):
    archive = Archive.create(tmp_path / "archive", "https://youtu.be/abcdefghijk", "video")
    item = {"id": "abcdefghijk", "extractor_key": "Youtube", "title": "fixture"}
    archive.record_discovery([item], complete=True)
    engine_pid = tmp_path / "engine.pid"
    child_pid = tmp_path / "child.pid"
    writes = archive.root / "shared.part"
    writer = textwrap.dedent(f"""
        import os,pathlib,signal,sys,time
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))
        fd = os.open({str(writes)!r}, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        while True:
            os.write(fd, (str(os.getpid()) + '\\n').encode())
            time.sleep(0.01)
    """)
    engine = tmp_path / "engine.py"
    engine.write_text(
        textwrap.dedent(f"""
        import os,pathlib,signal,subprocess,sys,time
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        pathlib.Path({str(engine_pid)!r}).write_text(str(os.getpid()))
        subprocess.Popen([sys.executable, '-c', {writer!r}, {str(child_pid)!r}])
        while True: time.sleep(0.01)
    """)
    )
    harness = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        from ytp.archive import Archive
        from ytp.runner import Runner
        archive = Archive.open({str(archive.root)!r})
        with archive.lock():
            archive.mark_started({item!r}, 'original')
            Runner((sys.executable, {str(engine)!r})).download(
                'https://youtu.be/abcdefghijk', Path({str(archive.root)!r}))
    """)
    parent = subprocess.Popen(
        [sys.executable, "-c", harness],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        wait_until(lambda: child_pid.exists() and writes.exists() and writes.stat().st_size > 0)
        pids = [int(engine_pid.read_text()), int(child_pid.read_text())]
        parent.send_signal(termination)
        assert parent.wait(timeout=5) == -termination
        # Both writers deliberately ignore graceful signals. During their grace
        # interval the guardian must retain both original flock descriptions.
        assert all(is_running(pid) for pid in pids)
        for lock in (archive.meta / "archive.lock", archive.root / ".ytp-download.lock"):
            with pytest.raises(LockError):
                with FileLock(lock):
                    pytest.fail("A surviving writer lost exclusivity")
        with FileLock(archive.meta / "archive.lock", timeout=8):
            with FileLock(archive.root / ".ytp-download.lock", timeout=8):
                assert not any(is_running(pid) for pid in pids)
                before = writes.read_bytes()
                time.sleep(0.1)
                assert writes.read_bytes() == before
        assert archive.recover_interrupted() == 1
        # A new production Runner may now write the same destination safely.
        second = tmp_path / "second.py"
        second.write_text(
            f"from pathlib import Path\nPath({str(writes)!r}).write_bytes(b'new writer')\n"
        )
        Runner((sys.executable, str(second))).download("https://youtu.be/abcdefghijk", archive.root)
        assert writes.read_bytes() == b"new writer"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=5)
        kill_fixture_group(engine_pid)


def descendant_program(pid_file, *, keep_leader):
    child = textwrap.dedent(f"""
        import os,pathlib,signal,time
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
        time.sleep(30)
    """)
    return textwrap.dedent(f"""
        import pathlib,subprocess,sys,time
        subprocess.Popen([sys.executable, '-c', {child!r}])
        deadline = time.monotonic() + 5
        while not pathlib.Path({str(pid_file)!r}).exists():
            if time.monotonic() > deadline: raise RuntimeError('child startup')
            time.sleep(0.01)
        if {keep_leader!r}: time.sleep(30)
    """)


def test_runner_without_timeout_returns_after_leader_exits_with_open_pipes(tmp_path):
    pid = tmp_path / "child.pid"
    engine = tmp_path / "engine.py"
    engine.write_text(descendant_program(pid, keep_leader=False))
    outer = textwrap.dedent(f"""
        import json,sys
        from pathlib import Path
        from ytp.runner import Runner
        result = Runner((sys.executable, {str(engine)!r})).download(
            'https://example.test/fixture.wav', Path({str(tmp_path / "download")!r}))
        print(json.dumps(result))
    """)
    try:
        result = subprocess.run(
            [sys.executable, "-c", outer], capture_output=True, text=True, timeout=12, check=True
        )
        assert json.loads(result.stdout)["status"] == "failed"
        wait_until(lambda: not is_running(int(pid.read_text())))
    finally:
        if pid.exists() and is_running(int(pid.read_text())):
            os.kill(int(pid.read_text()), signal.SIGKILL)


def test_engine_probe_timeout_stops_its_descendant_before_releasing_lock(tmp_path):
    pid = tmp_path / "child.pid"
    engine = tmp_path / "probe.py"
    engine.write_text(descendant_program(pid, keep_leader=True))
    started = time.monotonic()
    with FileLock(tmp_path / "engine.lock"):
        with pytest.raises(EngineError):
            _run((sys.executable, str(engine)), timeout=1)
        assert not is_running(int(pid.read_text()))
    assert time.monotonic() - started < 8
    with FileLock(tmp_path / "engine.lock"):
        pass


def test_capture_leader_exit_closes_inherited_pipes_without_waiting_for_probe_timeout(tmp_path):
    pid = tmp_path / "child.pid"
    started = time.monotonic()
    result = run_capture(
        (sys.executable, "-c", descendant_program(pid, keep_leader=False)), timeout=20
    )
    assert result.returncode == 0
    assert time.monotonic() - started < 5
    assert not is_running(int(pid.read_text()))


def test_spawn_failure_releases_only_its_lease_and_preserves_outer_lock(tmp_path):
    lock = tmp_path / "lock"
    with FileLock(lock):
        with pytest.raises(RunnerError, match="Could not start"):
            Runner((str(tmp_path / "missing-engine"),))._run([], on_stdout=lambda _: None)
        with pytest.raises(LockError):
            with FileLock(lock):
                pytest.fail("Startup failure dropped the caller's lock")
    with FileLock(lock):
        pass


@pytest.mark.parametrize("failed_pipe", [1, 2])
def test_pipe_setup_failure_releases_all_temporary_lock_leases(tmp_path, monkeypatch, failed_pipe):
    real_pipe = os.pipe
    calls = 0

    def fail_pipe():
        nonlocal calls
        calls += 1
        if calls == failed_pipe:
            raise OSError("fixture pipe allocation failure")
        return real_pipe()

    lock = tmp_path / "lock"
    with FileLock(lock):
        monkeypatch.setattr(os, "pipe", fail_pipe)
        with pytest.raises(OSError, match="pipe allocation failure"):
            spawn_owned((sys.executable, "-c", "pass"), {})
    with FileLock(lock):
        pass


def test_failed_job_close_is_unconfirmed_and_can_be_retried():
    class FailedCloseJob:
        attempts = 0

        def close(self):
            self.attempts += 1
            if self.attempts == 1:
                raise OSError("fixture handle close failure")

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=5)
    job = FailedCloseJob()
    owner = ProcessOwner(process, job=job)
    with pytest.raises(ProcessError, match="shutdown could not be confirmed"):
        owner.close()
    assert not owner.closed
    owner.close()
    assert owner.closed
    assert job.attempts == 2


def test_stalled_guardian_reports_bounded_shutdown_and_retains_lock_lease(tmp_path):
    # Inject a real SIGSTOP immediately after the production guardian announces
    # shutdown. This exercises its caller's bound without needing a kernel task
    # stuck in uninterruptible I/O, and leaves a live writer behind that lease.
    import ytp.processes

    source = Path(ytp.processes.__file__).with_name("_supervise.py").read_text()
    source = source.replace(
        "    _signal_group(process.pid, signal.SIGINT)",
        "    os.kill(os.getpid(), signal.SIGSTOP)\n    _signal_group(process.pid, signal.SIGINT)",
        1,
    )
    (tmp_path / "_supervise.py").write_text(source)
    child_pid = tmp_path / "child.pid"
    guardian_pid = tmp_path / "guardian.pid"
    lock = tmp_path / "lock"
    command = descendant_program(child_pid, keep_leader=False)
    harness = textwrap.dedent(f"""
        import json,os,pathlib,signal,sys,time
        import ytp.processes as processes
        from ytp.common import FileLock, LockError
        from ytp.processes import ProcessError
        processes.__file__ = {str(tmp_path / "processes.py")!r}
        process = owner = None
        try:
            with FileLock(pathlib.Path({str(lock)!r})):
                process, owner = processes.spawn_owned(
                    [sys.executable, '-c', {command!r}], {{}})
                pathlib.Path({str(guardian_pid)!r}).write_text(str(process.pid))
                started = time.monotonic()
                try:
                    owner.wait()
                except ProcessError:
                    elapsed = time.monotonic() - started
                else:
                    raise AssertionError('stalled guardian reported completion')
            # The caller's FileLock is now closed; only the guardian has a lease.
            try:
                with FileLock(pathlib.Path({str(lock)!r})):
                    raise AssertionError('stalled guardian released its lease')
            except LockError:
                pass
            os.kill(int(pathlib.Path({str(child_pid)!r}).read_text()), 0)
        finally:
            if process is not None:
                os.kill(process.pid, signal.SIGCONT)
                process.wait(timeout=5)
                owner.close()
        with FileLock(pathlib.Path({str(lock)!r})):
            pass
        print(json.dumps({{'elapsed': elapsed}}))
    """)
    try:
        result = subprocess.run(
            [sys.executable, "-c", harness], capture_output=True, text=True, timeout=15, check=True
        )
        assert json.loads(result.stdout)["elapsed"] < 8
        assert not is_running(int(child_pid.read_text()))
    finally:
        if guardian_pid.exists():
            try:
                os.kill(int(guardian_pid.read_text()), signal.SIGCONT)
            except ProcessLookupError:
                pass
        if child_pid.exists() and is_running(int(child_pid.read_text())):
            os.killpg(os.getpgid(int(child_pid.read_text())), signal.SIGKILL)
