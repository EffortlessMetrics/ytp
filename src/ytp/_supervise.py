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
import select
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


def _signal_group(pid: int, selected: int) -> None:
    try:
        os.killpg(pid, selected)
    except ProcessLookupError:
        pass


def _stop_group(process: subprocess.Popen, grace: float) -> int:
    _signal_group(process.pid, signal.SIGINT)
    deadline = time.monotonic() + grace
    # The leader remains a zombie if it has exited. Never release its PID before
    # the final group signal, including when only a grandchild is still writing.
    while time.monotonic() < deadline:
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    _signal_group(process.pid, signal.SIGKILL)
    result = process.wait()
    while True:
        try:
            while os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return result
        # An uninterruptible kernel wait is not a reason to release exclusivity.
        # The caller bounds its own wait; this guardian retains the leases.
        time.sleep(0.05)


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
        if _STOP or select.select([owner_fd], [], [], 0)[0]:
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
            if select.select([owner_fd], [], [], 0.05)[0]:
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
            result = _stop_group(child, grace)
        _report(ready_fd, {"complete": True})
        for descriptor in (owner_fd, ready_fd, *leases):
            if descriptor >= 0:
                os.close(descriptor)
    return 125 if failed else result if result >= 0 else 128 - result


if __name__ == "__main__":
    raise SystemExit(main())
