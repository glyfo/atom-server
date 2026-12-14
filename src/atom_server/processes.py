from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Any

from . import config as _config


def _windows_pid_alive(pid: int, kernel32: Any | None = None, last_error: Any | None = None) -> bool:
    """Check process state without treating a stale Windows PID as alive."""
    if pid <= 0:
        return False
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if last_error is None:
        last_error = ctypes.get_last_error
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = last_error()
        if error in {87, 1168}:  # ERROR_INVALID_PARAMETER, ERROR_NOT_FOUND
            return False
        # Access denied and unknown errors are inconclusive. Keep the record so
        # callers will still require ownership verification before stopping it.
        return True
    try:
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        result = wait(handle, 0)
        if result == 0:  # WAIT_OBJECT_0: process has exited
            return False
        if result == 258:  # WAIT_TIMEOUT: process is still running
            return True
        return True
    finally:
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)


def _windows_terminate_pid(pid: int, marker: str, timeout_ms: int = 5000) -> tuple[bool, str | None]:
    """Force-terminate a process after rechecking its marker through an open handle."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    handle = open_process(0x00100000 | 0x1000 | 0x0001, False, pid)  # SYNCHRONIZE | QUERY_LIMITED | TERMINATE
    if not handle:
        error = ctypes.get_last_error()
        if error in {87, 1168}:
            return True, None
        return False, f"OpenProcess failed with Windows error {error}"
    try:
        # Keep this handle open while checking the command line. Windows cannot
        # recycle the PID until the handle closes, so the marker check and
        # TerminateProcess apply to the same process object.
        line = command_line(pid)
        if not line or marker.lower() not in line.lower():
            return False, "Atom process marker could not be verified on the open Windows process"
        terminate = kernel32.TerminateProcess
        terminate.argtypes = [wintypes.HANDLE, wintypes.UINT]
        terminate.restype = wintypes.BOOL
        if not terminate(handle, 1):
            error = ctypes.get_last_error()
            # The process may have exited between opening the handle and the
            # termination request. A signaled handle confirms that outcome.
            wait = kernel32.WaitForSingleObject
            wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            wait.restype = wintypes.DWORD
            if wait(handle, 0) == 0:
                return True, None
            return False, f"TerminateProcess failed with Windows error {error}"
        wait = kernel32.WaitForSingleObject
        wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        wait.restype = wintypes.DWORD
        if wait(handle, timeout_ms) == 0:
            return True, None
        return False, "process did not exit before the termination timeout"
    finally:
        close = kernel32.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        close(handle)


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def command_line(pid: int) -> str | None:
    if os.name != "nt": return None
    code, output = _config.run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine"])
    if code == 0 and output:
        return output.strip()
    code, output = _config.run_command(["wmic", "process", "where", f"processid={pid}", "get", "CommandLine", "/value"])
    if code == 0 and "CommandLine=" in output: return output.split("CommandLine=", 1)[1].strip()
    return None


def process_executable(pid: int) -> str | None:
    """Return the Windows executable path for a process owned by this user."""
    if os.name != "nt":
        return None
    process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if process:
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = ctypes.c_ulong(len(buffer))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                return buffer.value
        finally:
            ctypes.windll.kernel32.CloseHandle(process)
    code, output = _config.run_command(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"(Get-Process -Id {pid}).Path"])
    if code == 0 and output:
        return output.strip()
    code, output = _config.run_command(["wmic", "process", "where", f"processid={pid}", "get", "ExecutablePath", "/value"])
    if code == 0 and "ExecutablePath=" in output:
        return output.split("ExecutablePath=", 1)[1].strip()
    return None


def same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def is_owned_process(record: dict | None, pid: int, expected_executable: str | None = None) -> bool:
    if not record or record.get("pid") != pid or not record.get("marker") or not pid_alive(pid): return False
    line = command_line(pid)
    if line:
        return record["marker"].lower() in line.lower()
    executable = record.get("executable") or expected_executable
    observed_executable = process_executable(pid)
    return isinstance(executable, str) and bool(observed_executable) and same_path(executable, observed_executable)


