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


@pytest.mark.parametrize("termination_name", ["SIGTERM", "SIGKILL"])
def test_parent_death_keeps_archive_and_destination_locked_until_writers_stop(
    tmp_path, termination_name
):
    termination = getattr(signal, termination_name)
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
        record = pathlib.Path({str(pid_file)!r})
        pending = record.with_suffix('.pending')
        pending.write_text(str(os.getpid()))
        pending.replace(record)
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


@pytest.mark.parametrize("fault", ["stop", "exception"])
def test_stalled_guardian_reports_bounded_shutdown_and_retains_lock_lease(tmp_path, fault):
    # Inject either SIGSTOP or an unexpected exception immediately after the
    # production guardian announces shutdown. A live writer remains behind its
    # lock lease while the caller must return a bounded, useful failure.
    import ytp.processes

    source = Path(ytp.processes.__file__).with_name("_supervise.py").read_text()
    injection = (
        "    os.kill(os.getpid(), signal.SIGSTOP)\n"
        if fault == "stop"
        else "    raise RuntimeError('fixture cleanup failure token=must-not-appear')\n"
    )
    source = source.replace(
        "    signaled = _signal_group(process.pid, signal.SIGINT)",
        injection + "    signaled = _signal_group(process.pid, signal.SIGINT)",
        1,
    )
    if fault == "exception":
        source = source.replace(
            "    reported = False\n",
            "    if not globals().get('_fixture_observation_failed'):\n"
            "        globals()['_fixture_observation_failed'] = True\n"
            "        raise RuntimeError('fixture observation fallback failure')\n"
            "    reported = False\n",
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
                except ProcessError as error:
                    elapsed = time.monotonic() - started
                    diagnostic = str(error)
                else:
                    raise AssertionError('stalled guardian reported completion')
            # The caller's FileLock is now closed; only the guardian has a lease.
            try:
                with FileLock(pathlib.Path({str(lock)!r})):
                    raise AssertionError('stalled guardian released its lease')
            except LockError:
                pass
            os.kill(int(pathlib.Path({str(child_pid)!r}).read_text()), 0)
            descriptor = owner.status_fd
            assert descriptor is not None
            owner.dispose()
            assert owner.owner_fd is None and owner.status_fd is None
            try:
                os.fstat(descriptor)
            except OSError:
                pass
            else:
                raise AssertionError('abandoned status descriptor stayed open')
        finally:
            if process is not None:
                os.kill(process.pid, signal.SIGCONT)
                if {fault == "exception"!r}:
                    # The exception path observes without re-signaling a group
                    # whose leader may already be reaped. End our fixture.
                    pid = int(pathlib.Path({str(child_pid)!r}).read_text())
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                process.wait(timeout=5)
                owner.dispose()
        with FileLock(pathlib.Path({str(lock)!r})):
            pass
        print(json.dumps({{'elapsed': elapsed, 'diagnostic': diagnostic}}))
    """)
    try:
        result = subprocess.run(
            [sys.executable, "-c", harness], capture_output=True, text=True, timeout=15, check=True
        )
        outcome = json.loads(result.stdout)
        assert outcome["elapsed"] < 8
        if fault == "exception":
            assert "fixture cleanup failure" in outcome["diagnostic"]
            assert "must-not-appear" not in outcome["diagnostic"]
        assert not is_running(int(child_pid.read_text()))
    finally:
        if guardian_pid.exists():
            try:
                os.kill(int(guardian_pid.read_text()), signal.SIGCONT)
            except ProcessLookupError:
                pass
        if child_pid.exists() and is_running(int(child_pid.read_text())):
            os.killpg(os.getpgid(int(child_pid.read_text())), signal.SIGKILL)


def test_zombie_group_permission_denial_requires_reap_then_absence(monkeypatch):
    from ytp._supervise import _leader_exited, _stop_group

    process = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    real_killpg = os.killpg
    attempts = []

    def darwin_killpg(pid, selected):
        assert pid == process.pid
        attempts.append((selected, process.returncode))
        if process.returncode is None:
            # XNU excludes SZOMB members and reports EPERM for this group.
            raise PermissionError(1, "fixture zombie-only process group")
        return real_killpg(pid, selected)

    try:
        wait_until(lambda: _leader_exited(process))
        monkeypatch.setattr(os, "killpg", darwin_killpg)
        assert _stop_group(process, 0) == 0
        assert attempts == [(signal.SIGINT, None), (signal.SIGKILL, None), (0, 0)]
    finally:
        process.wait(timeout=5)


def test_group_probe_permission_denial_is_not_exit_proof(monkeypatch):
    from ytp._supervise import _wait_group_exit

    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=5)
    attempts = 0

    def denied_then_absent(pid, selected):
        nonlocal attempts
        assert pid == process.pid
        assert selected == 0
        attempts += 1
        if attempts == 1:
            raise PermissionError(1, "fixture group still unconfirmed")
        if attempts == 2:
            raise ProcessLookupError(3, "fixture group now absent")
        raise AssertionError("group absence was not recognized")

    monkeypatch.setattr(os, "killpg", denied_then_absent)
    assert _wait_group_exit(process) == 0
    assert attempts == 2


def test_late_supervisor_error_survives_confirmed_cleanup(tmp_path, monkeypatch):
    import ytp.processes

    source = Path(ytp.processes.__file__).with_name("_supervise.py").read_text()
    source = source.replace(
        "def _leader_exited(process: subprocess.Popen) -> bool:",
        "def _leader_exited(process: subprocess.Popen) -> bool:\n"
        "    raise RuntimeError('fixture observation failure token=must-not-appear')",
        1,
    )
    source = source.replace(
        "    signaled = _signal_group(process.pid, signal.SIGINT)",
        "    _report(status_fd, {'shutdown_error': 'fixture secondary cleanup note'})\n"
        "    signaled = _signal_group(process.pid, signal.SIGINT)",
        1,
    )
    (tmp_path / "_supervise.py").write_text(source)
    monkeypatch.setattr(ytp.processes, "__file__", str(tmp_path / "processes.py"))
    result = run_capture([sys.executable, "-c", "pass"], timeout=10)
    assert result.returncode == 125
    assert "fixture observation failure" in result.stderr
    assert "must-not-appear" not in result.stderr


def test_owned_capture_and_guardian_support_descriptors_above_select_limit(tmp_path):
    import resource

    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1200:
        pytest.skip("The host hard limit cannot exercise descriptors above FD_SETSIZE")
    harness = textwrap.dedent(f"""
        import os,resource,sys
        from pathlib import Path
        from ytp.common import FileLock
        from ytp.processes import run_capture
        soft,hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = 2048 if hard == resource.RLIM_INFINITY else min(hard, 2048)
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        held = []
        try:
            while not held or held[-1] < 1100:
                held.append(os.open(os.devnull, os.O_RDONLY))
            with FileLock(Path({str(tmp_path / "lock")!r})):
                result = run_capture([sys.executable, '-c', 'print(42)'], timeout=10)
                assert result.returncode == 0, result
                assert result.stdout == '42\\n', result
        finally:
            for descriptor in held:
                os.close(descriptor)
    """)
    subprocess.run([sys.executable, "-c", harness], capture_output=True, timeout=15, check=True)


def test_delayed_capture_does_not_recopy_accumulated_output_on_each_poll(monkeypatch):
    copied_on_timeout = 0
    original_init = subprocess.TimeoutExpired.__init__

    def count_copies(self, cmd, timeout, output=None, stderr=None):
        nonlocal copied_on_timeout
        copied_on_timeout += len(output or b"") + len(stderr or b"")
        original_init(self, cmd, timeout, output=output, stderr=stderr)

    monkeypatch.setattr(subprocess.TimeoutExpired, "__init__", count_copies)
    blocks = 48
    stdout_size = blocks * 262144
    stderr_size = blocks * 131072
    command = textwrap.dedent(f"""
        import sys,time
        for _ in range({blocks}):
            sys.stdout.buffer.write(b'o' * 262144)
            sys.stdout.buffer.flush()
            sys.stderr.buffer.write(b'e' * 131072)
            sys.stderr.buffer.flush()
            time.sleep(0.02)
    """)
    result = run_capture([sys.executable, "-c", command], timeout=10)
    assert result.returncode == 0
    assert len(result.stdout) == stdout_size and result.stdout.count("o") == stdout_size
    assert len(result.stderr) == stderr_size and result.stderr.count("e") == stderr_size
    # The previous 100ms communicate loop reconstructed all output at each
    # timeout, copying this delayed stream several times over before returning.
    assert copied_on_timeout <= stdout_size + stderr_size


@pytest.mark.parametrize("operation", ["capture", "runner", "startup"])
def test_terminal_abandonment_disposes_ipc_and_eventually_closes_streams(tmp_path, operation):
    import ytp.processes

    source = Path(ytp.processes.__file__).with_name("_supervise.py").read_text()
    source = source.replace(
        "    signaled = _signal_group(process.pid, signal.SIGINT)",
        "    os.kill(os.getpid(), signal.SIGSTOP)\n"
        "    signaled = _signal_group(process.pid, signal.SIGINT)",
        1,
    )
    (tmp_path / "_supervise.py").write_text(source)
    child_pid = tmp_path / "child.pid"
    guardian_pid = tmp_path / "guardian.pid"
    lock = tmp_path / "lock"
    command = descendant_program(child_pid, keep_leader=False)
    harness = textwrap.dedent(f"""
        import os,pathlib,signal,sys,time
        import ytp.processes as processes
        from ytp.common import FileLock, LockError
        from ytp.processes import ProcessError
        from ytp.runner import Runner
        processes.__file__ = {str(tmp_path / "processes.py")!r}
        owners = []
        original_started = processes.ProcessOwner.wait_started
        def record_started(owner):
            original_started(owner)
            owners.append((owner, owner.status_fd, owner.owner_fd))
            pathlib.Path({str(guardian_pid)!r}).write_text(str(owner.process.pid))
            if {operation == "startup"!r}:
                raise OSError('fixture refused after ownership startup')
        processes.ProcessOwner.wait_started = record_started
        try:
            with FileLock(pathlib.Path({str(lock)!r})):
                started = time.monotonic()
                try:
                    command = [sys.executable, '-c', {command!r}]
                    if {operation == "runner"!r}:
                        Runner(command)._run([], on_stdout=lambda _: None)
                    else:
                        processes.run_capture(command, timeout=20)
                except ProcessError:
                    assert time.monotonic() - started < 8
                else:
                    raise AssertionError('abandoned cleanup reported success')
            owner, status_fd, lifetime_fd = owners[0]
            assert owner.status_fd is None and owner.owner_fd is None
            for descriptor in (status_fd, lifetime_fd):
                try:
                    os.fstat(descriptor)
                except OSError:
                    pass
                else:
                    raise AssertionError('abandoned IPC descriptor stayed open')
            try:
                with FileLock(pathlib.Path({str(lock)!r})):
                    raise AssertionError('abandonment released the guardian lease')
            except LockError:
                pass
            os.kill(int(pathlib.Path({str(child_pid)!r}).read_text()), 0)
        finally:
            if owners:
                owner = owners[0][0]
                os.kill(owner.process.pid, signal.SIGCONT)
                owner.process.wait(timeout=5)
                deadline = time.monotonic() + 5
                pipes = (owner.process.stdout, owner.process.stderr)
                while not all(pipe.closed for pipe in pipes) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert all(pipe.closed for pipe in pipes)
                owner.dispose()
        with FileLock(pathlib.Path({str(lock)!r})):
            pass
    """)
    try:
        subprocess.run(
            [sys.executable, "-c", harness], capture_output=True, text=True, timeout=15, check=True
        )
        assert not is_running(int(child_pid.read_text()))
    finally:
        if guardian_pid.exists():
            try:
                os.kill(int(guardian_pid.read_text()), signal.SIGCONT)
            except ProcessLookupError:
                pass
        if child_pid.exists() and is_running(int(child_pid.read_text())):
            os.killpg(os.getpgid(int(child_pid.read_text())), signal.SIGKILL)


@pytest.mark.parametrize("failed_reader", [1, 2])
def test_reader_start_failure_stops_owned_writers_and_closes_unclaimed_pipes(
    tmp_path, failed_reader
):
    child_pid = tmp_path / "child.pid"
    lock = tmp_path / "lock"
    command = descendant_program(child_pid, keep_leader=True)
    harness = textwrap.dedent(f"""
        import pathlib,sys,threading,time
        import ytp.runner as runner
        from ytp.common import FileLock, LockError
        owners = []
        started_readers = []
        original_spawn = runner._spawn_process
        def record_spawn(*args, **kwargs):
            process, owner = original_spawn(*args, **kwargs)
            owners.append(owner)
            return process, owner
        runner._spawn_process = record_spawn
        original_start = threading.Thread.start
        attempts = 0
        def fail_reader_start(thread):
            global attempts
            attempts += 1
            if attempts == {failed_reader}:
                deadline = time.monotonic() + 5
                while not pathlib.Path({str(child_pid)!r}).exists():
                    if time.monotonic() >= deadline:
                        raise AssertionError('fixture child never started')
                    time.sleep(0.01)
                raise RuntimeError('fixture reader creation failure')
            original_start(thread)
            started_readers.append(thread)
        threading.Thread.start = fail_reader_start
        try:
            with FileLock(pathlib.Path({str(lock)!r})):
                try:
                    runner.Runner([sys.executable, '-c', {command!r}])._run(
                        [], on_stdout=lambda _: None)
                except runner.RunnerError as error:
                    assert 'fixture reader creation failure' in str(error), error
                else:
                    raise AssertionError('reader startup failure reported success')
                owner = owners[0]
                assert owner.process.poll() is not None
                assert owner.status_fd is None and owner.owner_fd is None
                assert owner.process.stdout.closed and owner.process.stderr.closed
                assert len(started_readers) == {failed_reader - 1}
                assert not any(thread.is_alive() for thread in started_readers)
                try:
                    with FileLock(pathlib.Path({str(lock)!r})):
                        raise AssertionError('cleanup dropped the caller lock')
                except LockError:
                    pass
            with FileLock(pathlib.Path({str(lock)!r})):
                pass
        finally:
            if owners:
                owners[0].stop(grace=0)
                owners[0].dispose()
    """)
    try:
        subprocess.run(
            [sys.executable, "-c", harness], capture_output=True, text=True, timeout=12, check=True
        )
        assert not is_running(int(child_pid.read_text()))
    finally:
        if child_pid.exists() and is_running(int(child_pid.read_text())):
            os.killpg(os.getpgid(int(child_pid.read_text())), signal.SIGKILL)
