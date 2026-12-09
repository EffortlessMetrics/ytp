"""Own Windows download descendants with a non-inheritable Job Object.

Only imported by Windows execution paths. The child starts suspended, is assigned
to our job, then its primary thread is resumed. This prevents it from creating an
unowned descendant between CreateProcess and AssignProcessToJobObject.

API contracts:
https://learn.microsoft.com/windows/win32/procthread/job-objects
https://learn.microsoft.com/windows/win32/procthread/process-creation-flags
https://learn.microsoft.com/windows/win32/api/tlhelp32/ns-tlhelp32-threadentry32
"""

from __future__ import annotations

import ctypes
import os
import time
from functools import cache
from typing import Any

CREATE_SUSPENDED = 0x00000004
_KILL_ON_JOB_CLOSE = 0x00002000
_EXTENDED_LIMIT_INFORMATION = 9
_BASIC_ACCOUNTING_INFORMATION = 1
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_THREAD_SUSPEND_RESUME = 0x0002
_THREAD_TERMINATE = 0x0001
_SNAPTHREAD = 0x00000004
_ERROR_NO_MORE_FILES = 18
_ERROR_NOT_FOUND = 1168

# Fixed-width Windows ABI types, independent of the host's C long width.
_DWORD = ctypes.c_uint32
_LONG = ctypes.c_int32
_HANDLE = ctypes.c_void_p
_BOOL = ctypes.c_int32


class _BasicLimit(ctypes.Structure):
    _layout_ = "ms"
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", _DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", _DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", _DWORD),
        ("SchedulingClass", _DWORD),
    ]


class _IOCounters(ctypes.Structure):
    _layout_ = "ms"
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _ExtendedLimit(ctypes.Structure):
    _layout_ = "ms"
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IOCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ThreadEntry(ctypes.Structure):
    _layout_ = "ms"
    _fields_ = [
        ("dwSize", _DWORD),
        ("cntUsage", _DWORD),
        ("th32ThreadID", _DWORD),
        ("th32OwnerProcessID", _DWORD),
        ("tpBasePri", _LONG),
        ("tpDeltaPri", _LONG),
        ("dwFlags", _DWORD),
    ]


class _BasicAccounting(ctypes.Structure):
    _layout_ = "ms"
    _fields_ = [
        ("TotalUserTime", ctypes.c_int64),
        ("TotalKernelTime", ctypes.c_int64),
        ("ThisPeriodTotalUserTime", ctypes.c_int64),
        ("ThisPeriodTotalKernelTime", ctypes.c_int64),
        ("TotalPageFaultCount", _DWORD),
        ("TotalProcesses", _DWORD),
        ("ActiveProcesses", _DWORD),
        ("TotalTerminatedProcesses", _DWORD),
    ]


@cache
def _api() -> Any:
    if os.name != "nt":
        raise OSError("Windows Job Objects are only available on Windows")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    signatures = {
        "CreateJobObjectW": ([ctypes.c_void_p, ctypes.c_wchar_p], _HANDLE),
        "SetInformationJobObject": ([_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD], _BOOL),
        "AssignProcessToJobObject": ([_HANDLE, _HANDLE], _BOOL),
        "TerminateJobObject": ([_HANDLE, _DWORD], _BOOL),
        "QueryInformationJobObject": (
            [_HANDLE, ctypes.c_int, ctypes.c_void_p, _DWORD, ctypes.POINTER(_DWORD)],
            _BOOL,
        ),
        "OpenProcess": ([_DWORD, _BOOL, _DWORD], _HANDLE),
        "CloseHandle": ([_HANDLE], _BOOL),
        "CreateToolhelp32Snapshot": ([_DWORD, _DWORD], _HANDLE),
        "Thread32First": ([_HANDLE, ctypes.POINTER(_ThreadEntry)], _BOOL),
        "Thread32Next": ([_HANDLE, ctypes.POINTER(_ThreadEntry)], _BOOL),
        "OpenThread": ([_DWORD, _BOOL, _DWORD], _HANDLE),
        "ResumeThread": ([_HANDLE], _DWORD),
        "CancelSynchronousIo": ([_HANDLE], _BOOL),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arguments
        function.restype = result
    return kernel


def _error(operation: str) -> OSError:
    if os.name == "nt":
        code = ctypes.get_last_error()
        return OSError(code, f"{operation}: {ctypes.FormatError(code).strip()}")
    return OSError(operation)


def _last_error() -> int:
    if os.name == "nt":
        return ctypes.get_last_error()
    raise OSError("Windows error information is unavailable on this platform")


class WindowsJob:
    """The sole job handle stays with YTP; closing it kills all owned descendants."""

    def __init__(self) -> None:
        self._kernel = _api()
        self._handle = self._kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise _error("Cannot create a Windows download job")
        limits = _ExtendedLimit()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not self._kernel.SetInformationJobObject(
            self._handle, _EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            error = _error("Cannot set Windows download job limits")
            self.close()
            raise error

    @property
    def closed(self) -> bool:
        return self._handle is None

    def assign_and_resume(self, pid: int) -> None:
        """Assign a CREATE_SUSPENDED process before it can execute user code."""
        process = self._kernel.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            raise _error("Cannot open the suspended download process")
        try:
            if not self._kernel.AssignProcessToJobObject(self._handle, process):
                raise _error("Cannot assign the download process to its Windows job")
        finally:
            self._kernel.CloseHandle(process)
        self._resume_primary_thread(pid)

    def _resume_primary_thread(self, pid: int) -> None:
        # Popen closes CreateProcess's thread handle. Toolhelp supplies the
        # documented route to that thread without accessing Popen internals.
        snapshot = self._kernel.CreateToolhelp32Snapshot(_SNAPTHREAD, 0)
        if snapshot == _HANDLE(-1).value:
            raise _error("Cannot enumerate the suspended download thread")
        thread_ids = []
        try:
            entry = _ThreadEntry()
            entry.dwSize = ctypes.sizeof(entry)
            found = self._kernel.Thread32First(snapshot, ctypes.byref(entry))
            while found:
                if entry.th32OwnerProcessID == pid:
                    thread_ids.append(entry.th32ThreadID)
                entry.dwSize = ctypes.sizeof(entry)
                found = self._kernel.Thread32Next(snapshot, ctypes.byref(entry))
            if _last_error() != _ERROR_NO_MORE_FILES:
                raise _error("Cannot finish enumerating the suspended download thread")
        finally:
            self._kernel.CloseHandle(snapshot)
        if len(thread_ids) != 1:
            raise OSError(
                "Cannot identify a unique primary thread in the suspended download process"
            )
        thread = self._kernel.OpenThread(_THREAD_SUSPEND_RESUME, False, thread_ids[0])
        if not thread:
            raise _error("Cannot open the suspended download thread")
        try:
            previous = self._kernel.ResumeThread(thread)
            if previous == 0xFFFFFFFF:
                raise _error("Cannot resume the download thread")
            if previous != 1:
                raise OSError("The download thread had an unexpected suspension state")
        finally:
            self._kernel.CloseHandle(thread)

    def close(self) -> None:
        if self._handle is None:
            return
        # Closing the final handle requests termination but does not wait for
        # every descendant to stop. Keep ownership until accounting confirms
        # zero active processes, then let the caller release its file locks.
        if not self._kernel.TerminateJobObject(self._handle, 1):
            raise _error("Cannot terminate the Windows download job")
        deadline = time.monotonic() + 5
        while True:
            accounting = _BasicAccounting()
            if not self._kernel.QueryInformationJobObject(
                self._handle,
                _BASIC_ACCOUNTING_INFORMATION,
                ctypes.byref(accounting),
                ctypes.sizeof(accounting),
                None,
            ):
                raise _error("Cannot check the Windows download job")
            if not accounting.ActiveProcesses:
                break
            if time.monotonic() >= deadline:
                raise OSError("Cannot confirm that Windows download descendants stopped")
            time.sleep(0.02)
        if not self._kernel.CloseHandle(self._handle):
            raise _error("Cannot close the Windows download job")
        self._handle = None

    @staticmethod
    def cancel_reader_io(thread_id: int) -> None:
        """Cancel a blocked pipe read during bounded shutdown, without killing a thread."""
        kernel = _api()
        thread = kernel.OpenThread(_THREAD_TERMINATE, False, thread_id)
        if not thread:
            return  # The reader may already have exited.
        try:
            if not kernel.CancelSynchronousIo(thread):
                if _last_error() != _ERROR_NOT_FOUND:
                    raise _error("Cannot cancel a Windows download pipe read")
        finally:
            kernel.CloseHandle(thread)
