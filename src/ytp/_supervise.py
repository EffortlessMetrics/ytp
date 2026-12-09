"""Private POSIX guardian. Executed by filename with Python isolated mode.

The guardian inherits archive/engine lock descriptions before it starts work.
Only the YTP caller owns the write end of its lifetime pipe. Caller death closes
that pipe, so the guardian stops the writer group before releasing its leases.
This supervises ordinary child groups; it is not a sandbox for programs that
deliberately escape their group, nor protection against killing the guardian.
"""

from __future__ import annotations

import ctypes
import json
import os
import selectors
import signal
import subprocess
import sys
import time

_STOP = False


def _request_stop(_signal: int, _frame: object) -> None:
    global _STOP
    _STOP = True


def _subreaper() -> None:
    # Linux containers do not necessarily reap orphan grandchildren promptly.
    # Adopt and reap them ourselves so dead processes cannot retain the group ID.
    if sys.platform.startswith("linux"):
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "Cannot establish child supervision")


def _leader_exited(process: subprocess.Popen) -> bool:
    # Keep the group leader unreaped until after the last group signal. Its PID
    # therefore cannot be reused for an unrelated group while we are signaling.
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _signal_group(pid: int, selected: int) -> bool:
    try:
        os.killpg(pid, selected)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin filters zombies out of killpg's target list and returns EPERM
        # for a group containing only our unreaped leader. A denied signal is
        # not proof of exit: reap, then require ESRCH from the group probe.
        return False
    return True


def _wait_group_exit(process: subprocess.Popen, status_fd: int | None = None) -> int:
    reported = False

    def report(error: OSError) -> None:
        nonlocal reported
        if not reported and status_fd is not None:
            _report(status_fd, {"shutdown_error": f"Confirming writer exit: {error}"[:2000]})
            reported = True

    while process.returncode is None:
        try:
            process.wait(timeout=0.05)
        except subprocess.TimeoutExpired:
            continue
        except OSError as error:
            report(error)
            time.sleep(0.05)
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        except OSError as error:
            report(error)
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return process.returncode
        except OSError as error:
            # EPERM can also mean a live group we could not signal. Neither
            # that nor another observation failure permits releasing a lease.
            report(error)
        # No further group signals are sent after reaping the leader: its PID
        # may now be reused. Retain leases until group disappearance is proven.
        time.sleep(0.05)


def _stop_group(process: subprocess.Popen, grace: float, status_fd: int | None = None) -> int:
    signaled = _signal_group(process.pid, signal.SIGINT)
    deadline = time.monotonic() + grace
    # The leader remains a zombie if it has exited. Never release its PID before
    # the final group signal, including when only a grandchild is still writing.
    while time.monotonic() < deadline:
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    signaled = _signal_group(process.pid, signal.SIGKILL) and signaled
    if not signaled and status_fd is not None:
        _report(
            status_fd,
            {"shutdown_error": "Writer group signal denied; waiting for confirmed group exit"},
        )
    return _wait_group_exit(process, status_fd)


def _report(descriptor: int, message: dict) -> None:
    try:
        os.write(descriptor, json.dumps(message).encode() + b"\n")
    except OSError:
        # The caller may have died. Its missing status reader must never prevent
        # this guardian from stopping writers and releasing their lock leases.
        pass


def main() -> int:
    owner_fd, ready_fd = int(sys.argv[1]), int(sys.argv[2])
    leases = tuple(int(value) for value in sys.argv[3].split(",") if value)
    command = sys.argv[4:]
    for descriptor in (owner_fd, ready_fd, *leases):
        os.set_inheritable(descriptor, False)
    signal.signal(signal.SIGINT, _request_stop)
    signal.signal(signal.SIGTERM, _request_stop)
    child = None
    grace = 3.0
    result = 125
    failed = False
    try:
        _subreaper()
        with selectors.DefaultSelector() as lifetime:
            lifetime.register(owner_fd, selectors.EVENT_READ)
            if _STOP or lifetime.select(0):
                # Either EOF or a cancellation request already arrived. Do not
                # start a writer after the caller has abandoned startup.
                return 125
            child = subprocess.Popen(command, start_new_session=True, close_fds=True)
            _report(ready_fd, {"pid": child.pid})
            while not _STOP:
                if _leader_exited(child):
                    # A completed command has no further work for its descendants.
                    grace = 0
                    break
                if lifetime.select(0.05):
                    request = os.read(owner_fd, 64)
                    if request:
                        try:
                            grace = min(3.0, max(0.0, float(request)))
                        except ValueError:
                            pass
                    break
    except BaseException as error:
        failed = True
        _report(ready_fd, {"error": str(error)[:2000]})
    finally:
        if child is not None:
            _report(ready_fd, {"stopping": grace})
            try:
                result = _stop_group(child, grace, ready_fd)
            except BaseException as error:
                failed = True
                _report(ready_fd, {"shutdown_error": f"Stopping writer group: {error}"[:2000]})
                # A cleanup exception must not make guardian exit release live
                # writers. Keep the leases and observe, without signaling a
                # group whose leader may already have been reaped.
                while True:
                    try:
                        result = _wait_group_exit(child, ready_fd)
                        break
                    except BaseException:
                        # Even a failure in observation must keep the guardian
                        # alive with its leases. The caller has its own bound.
                        time.sleep(0.05)
        _report(ready_fd, {"complete": True})
        for descriptor in (owner_fd, ready_fd, *leases):
            if descriptor >= 0:
                os.close(descriptor)
    return 125 if failed else result if result >= 0 else 128 - result


if __name__ == "__main__":
    raise SystemExit(main())
