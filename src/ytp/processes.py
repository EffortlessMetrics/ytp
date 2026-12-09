"""Owned subprocesses for downloads, installation, diagnostics, and raw jobs."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .common import YTPError, duplicate_lock_descriptors, redact

if TYPE_CHECKING:
    from .windows_job import WindowsJob


class ProcessError(YTPError):
    """An owned process could not be stopped without releasing live writers."""


class ProcessOwner:
    def __init__(
        self,
        process: subprocess.Popen,
        *,
        job: WindowsJob | None = None,
        owner_fd: int | None = None,
        status_fd: int | None = None,
    ) -> None:
        self.process = process
        self.job = job
        self.owner_fd = owner_fd
        self.status_fd = status_fd
        self.closed = False
        self._status_buffer = b""
        self._started = False
        self._confirmed = False
        self._startup_error: str | None = None
        self._shutdown_error: str | None = None
        self._stop_deadline: float | None = None

    def _read_status(self, timeout: float = 0) -> None:
        if self.status_fd is None:
            return
        with selectors.DefaultSelector() as selector:
            selector.register(self.status_fd, selectors.EVENT_READ)
            while selector.select(timeout):
                chunk = os.read(self.status_fd, 8192)
                if not chunk:
                    os.close(self.status_fd)
                    self.status_fd = None
                    return
                self._status_buffer += chunk
                while b"\n" in self._status_buffer:
                    line, self._status_buffer = self._status_buffer.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError as error:
                        raise ProcessError(
                            "The writer supervisor sent an invalid status"
                        ) from error
                    if not isinstance(message, dict):
                        raise ProcessError("The writer supervisor sent an invalid status")
                    if isinstance(message.get("pid"), int):
                        self._started = True
                    if isinstance(message.get("error"), str):
                        self._startup_error = message["error"]
                    if isinstance(message.get("shutdown_error"), str):
                        self._shutdown_error = redact(message["shutdown_error"])[:1000]
                    if "stopping" in message:
                        grace = float(message["stopping"])
                        deadline = time.monotonic() + min(3.0, max(0.0, grace)) + 5
                        if self._stop_deadline is None:
                            self._stop_deadline = deadline
                        else:
                            self._stop_deadline = min(self._stop_deadline, deadline)
                    if message.get("complete") is True:
                        self._confirmed = True
                timeout = 0

    def wait_started(self) -> None:
        deadline = time.monotonic() + 5
        while not self._started:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OSError("The writer supervisor did not initialize within five seconds")
            self._read_status(remaining)
            if self._startup_error is not None and not self._started:
                raise OSError(
                    f"Could not start the supervised command: {redact(self._startup_error)[:1000]}"
                )
            if not self._started and self.status_fd is None:
                raise OSError("The writer supervisor did not establish process ownership")

    @staticmethod
    def _unconfirmed(reason: str | None = None) -> ProcessError:
        detail = f" Supervisor: {redact(reason)[:1000]}" if reason else ""
        return ProcessError(
            "Writer shutdown could not be confirmed. A running POSIX supervisor "
            f"retains archive and engine locks until its process group stops.{detail}"
        )

    @property
    def diagnostic(self) -> str | None:
        detail = self._startup_error or self._shutdown_error
        return redact(detail)[:1000] if detail else None

    def poll(self) -> int | None:
        self._read_status()
        result = self.process.poll()
        if result is not None and self.job is None:
            self._read_status()
            if not self._confirmed:
                raise self._unconfirmed(
                    self.diagnostic or f"Exited with status {result} before confirming cleanup"
                )
        if (
            result is None
            and self._stop_deadline is not None
            and time.monotonic() >= self._stop_deadline
        ):
            raise self._unconfirmed(self.diagnostic)
        return result

    def wait(self) -> int:
        while (result := self.poll()) is None:
            time.sleep(0.05)
        return result

    def _request_close(self, grace: float) -> None:
        if self.closed:
            return
        if self.job is not None:
            try:
                self.job.close()
            except OSError as error:
                # A failed handle close leaves ownership open for a retry. The
                # caller must not treat this as an ordinary command failure.
                raise self._unconfirmed(str(error)) from error
        if self.owner_fd is not None:
            try:
                os.write(self.owner_fd, str(grace).encode())
            except BrokenPipeError, OSError:
                pass
            finally:
                os.close(self.owner_fd)
                self.owner_fd = None
        self.closed = True
        deadline = time.monotonic() + grace + 5
        if self._stop_deadline is None:
            self._stop_deadline = deadline
        else:
            self._stop_deadline = min(self._stop_deadline, deadline)

    def _wait_stopped(self) -> None:
        assert self._stop_deadline is not None
        try:
            self.process.wait(timeout=max(0, self._stop_deadline - time.monotonic()))
        except subprocess.TimeoutExpired as error:
            self._read_status()
            raise self._unconfirmed(self.diagnostic) from error
        self.poll()
        if self.status_fd is not None:
            os.close(self.status_fd)
            self.status_fd = None

    def close(self) -> None:
        self._request_close(0)
        self._wait_stopped()

    def stop(self, grace: float = 3.0) -> None:
        grace = min(3.0, max(0.0, grace))
        if os.name == "nt" and self.job is not None and self.process.poll() is None:
            try:
                self.process.send_signal(signal.CTRL_BREAK_EVENT)
            except OSError, ValueError:
                pass
            try:
                self.process.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        self._request_close(grace)
        self._wait_stopped()

    def cancel_reader_io(self, thread_id: int) -> None:
        if self.job is not None:
            self.job.cancel_reader_io(thread_id)

    def dispose(self) -> None:
        """Release caller IPC after terminal use; guardian lock leases stay held.

        ``close`` remains retryable when shutdown is unconfirmed. Callers that
        abandon the owner must separately dispose these raw descriptors.
        """
        for attribute in ("owner_fd", "status_fd"):
            descriptor = getattr(self, attribute)
            if descriptor is not None:
                setattr(self, attribute, None)
                try:
                    os.close(descriptor)
                except OSError:
                    pass


def _spawn_posix(
    command: Sequence[str], options: dict[str, Any]
) -> tuple[subprocess.Popen, ProcessOwner]:
    leases: tuple[int, ...] = ()
    owner_read = owner_write = status_read = status_write = -1
    process = None
    owner = None
    try:
        leases = duplicate_lock_descriptors()
        owner_read, owner_write = os.pipe()
        status_read, status_write = os.pipe()
        guardian = Path(__file__).with_name("_supervise.py").resolve()
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(guardian),
                str(owner_read),
                str(status_write),
                ",".join(str(fd) for fd in leases),
                *command,
            ],
            **options,
            start_new_session=True,
            close_fds=True,
            pass_fds=(owner_read, status_write, *leases),
        )
        owner = ProcessOwner(process, owner_fd=owner_write, status_fd=status_read)
        owner_write = status_read = -1
        os.close(status_write)
        status_write = -1
        owner.wait_started()
        return process, owner
    except BaseException:
        try:
            if owner is not None:
                owner.close()
        finally:
            if owner is not None:
                owner.dispose()
            if process is not None:
                for pipe in (process.stdin, process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
        raise
    finally:
        for descriptor in (owner_read, owner_write, status_read, status_write, *leases):
            if descriptor >= 0:
                os.close(descriptor)


def spawn_owned(
    command: Sequence[str], options: dict[str, Any]
) -> tuple[subprocess.Popen, ProcessOwner]:
    """Start only after platform ownership and POSIX lock leases are established."""
    if os.name != "nt":
        return _spawn_posix(command, options)
    from .windows_job import CREATE_SUSPENDED, WindowsJob

    job = WindowsJob()
    process = None
    try:
        process = subprocess.Popen(
            list(command),
            **options,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_SUSPENDED,
        )
        job.assign_and_resume(process.pid)
        return process, ProcessOwner(process, job=job)
    except BaseException:
        cleanup_error = None
        try:
            job.close()
        except OSError as error:
            cleanup_error = error
        if process is not None:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired as error:
                raise ProcessOwner._unconfirmed() from error
            for pipe in (process.stdin, process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
        if cleanup_error is not None:
            raise ProcessOwner._unconfirmed() from cleanup_error
        raise


def run_capture(
    command: Sequence[str],
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Capture a bounded command while retaining ownership of its descendants."""
    deadline = time.monotonic() + max(0.1, timeout)
    process, owner = spawn_owned(
        command,
        {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "cwd": cwd,
        },
    )
    finished = threading.Event()
    output: tuple[str, str] | None = None
    capture_error: BaseException | None = None

    def collect() -> None:
        nonlocal output, capture_error
        try:
            # A timed communicate repeatedly joins all accumulated POSIX data
            # into TimeoutExpired. Collect once, while the caller below owns
            # deadline and descendant supervision independently.
            output = process.communicate()
        except BaseException as error:
            capture_error = error
        finally:
            # Only this collector closes streams after starting. Closing one
            # from the caller could block on its read lock after failed cleanup.
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError as error:
                        if capture_error is None:
                            capture_error = error
            finished.set()

    def collected() -> tuple[str, str]:
        if not finished.wait(5):
            raise ProcessError("The owned command stopped but its output streams did not close")
        if capture_error is not None:
            raise capture_error
        assert output is not None
        return output

    collector = threading.Thread(target=collect, name="ytp-capture", daemon=True)
    try:
        try:
            collector.start()
        except RuntimeError:
            # Thread creation failed before a reader could own either stream.
            for pipe in (process.stdout, process.stderr):
                if pipe is not None:
                    pipe.close()
            raise
        while not finished.is_set():
            if owner.poll() is not None:
                owner.close()
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                owner.stop()
                stdout, stderr = collected()
                raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
            finished.wait(min(0.05, remaining))
        stdout, stderr = collected()
        owner.close()
        if process.returncode == 125 and owner.diagnostic:
            stderr = f"{stderr}\nWriter supervisor: {owner.diagnostic}".strip()
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    except BaseException:
        owner.stop()
        raise
    finally:
        try:
            owner.close()
        finally:
            owner.dispose()
