"""Operating-system specific process handling: starting, watching and stopping runs.

Everything that differs between POSIX and Windows lives here, so the rest of
csauto never tests `sys.platform` itself. POSIX relies on sessions, signals
and procfs; Windows on process groups, the Win32 process API (through ctypes,
to keep the core free of third-party dependencies) and `taskkill`.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"

_EXIT_WRAPPER = Path(__file__).with_name("_exitwrap.py")


def with_exit_code(command: Sequence[object], exit_file: str) -> list[str]:
    """`command` behind csauto's wrapper, which writes its exit status to `exit_file` when it ends.

    The wrapper runs with this interpreter, as a file and in isolated mode
    (-I: no PYTHON* variables, no script or current directory, no user site),
    so nothing in the case folder, its working directory, can shadow a module
    it imports. The command it starts still gets the full environment.
    """
    return [sys.executable, "-I", str(_EXIT_WRAPPER), exit_file, *(str(part) for part in command)]


def spawn_detached(command: Sequence[str], **popen_kwargs: Any) -> subprocess.Popen:
    """Start `command` in its own process group, so it outlives csauto and can be stopped as a whole.

    On Windows the process also gets no console window, and leaves the job
    object it would inherit when that job allows it: VS Code starts the server
    in a job that kills every process in it when the editor closes, which
    would stop the runs too. Its input is empty unless given: a run never
    reads the terminal csauto was started from.
    """
    popen_kwargs.setdefault("stdin", subprocess.DEVNULL)
    if not IS_WINDOWS:
        return subprocess.Popen(command, start_new_session=True, **popen_kwargs)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **popen_kwargs)
    except PermissionError:
        # The job forbids leaving it: start inside it rather than not at all.
        return subprocess.Popen(command, creationflags=flags, **popen_kwargs)


# ---------------------------------------------------------------------------
# Liveness and identity
# ---------------------------------------------------------------------------


def _is_zombie(pid: int) -> bool:
    """True when the process has exited but its parent has not reaped it yet.

    Without procfs (macOS), report False and let the os.kill() answer stand.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    # The comm field is parenthesized and may itself contain spaces or
    # parentheses, so the state is the first token after the last ")".
    fields = stat.rpartition(")")[2].split()
    return bool(fields) and fields[0] == "Z"


def process_identity(pid: int) -> str | None:
    """What tells this process from a later one given the same PID, or None when unknown.

    POSIX: "<boot id>:<start ticks>" from procfs. Unlike wall-clock times,
    neither part changes when the clock is stepped (WSL2 resyncs often), at a
    DST change or with another timezone. Windows: "win:<creation time>", in
    100 ns units since 1601, which the clock does not change either once the
    process exists.
    """
    if IS_WINDOWS:
        created = _win_creation_time(pid)
        return None if created is None else f"win:{created}"
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        return f"{boot_id}:{stat.rpartition(')')[2].split()[19]}"
    except (OSError, IndexError):
        return None


def is_process_alive(pid: int, identity: str | None = None) -> bool:
    """Whether `pid` still runs (best effort).

    A zombie counts as dead. `os.kill(pid, 0)` still succeeds for a process that
    exited but was never reaped, which is what every run launched by the
    long-lived web server becomes: `run_cases` spawns it with Popen and never
    waits. Treating that as alive kept finished cases RUNNING forever.

    With `identity` (from process_identity at launch), a PID now held by
    another process counts as dead: the PID was reused, for instance after a
    reboot, possibly by another user's process.
    """
    alive = _win_is_alive(pid) if IS_WINDOWS else _posix_is_alive(pid)
    if alive and identity is not None:
        current = process_identity(pid)
        if current is not None and current != identity:
            return False
    return alive


def _posix_is_alive(pid: int) -> bool:
    with contextlib.suppress(ChildProcessError, OSError):
        # Reaps our own finished child: without /proc (macOS) nothing else tells it ended.
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # alive but owned by someone else: the caller checks the identity
    except OSError:
        return False
    if _is_zombie(pid):
        # Reap it when we are the parent, so the entry stops lingering in the
        # process table for the lifetime of the server.
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)
        return False
    return True


# ---------------------------------------------------------------------------
# Stopping
# ---------------------------------------------------------------------------


def terminate_tree(pid: int, grace: float = 1.0) -> None:
    """Best-effort stop of a run: the process started by spawn_detached and everything it started.

    POSIX: SIGTERM to the process group, then SIGKILL after `grace` seconds.
    Windows: `taskkill /T /F` at once. A console program in a group of its
    own cannot be asked to stop from outside its console, so there is nothing
    gentler to try first; solvers have their own way to stop cleanly (the
    adapter's control actions).
    """
    if IS_WINDOWS:
        _win_taskkill(pid)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        os.kill(pid, signal.SIGTERM)

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not is_process_alive(pid):
            return
        time.sleep(0.1)

    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Win32 helpers
# ---------------------------------------------------------------------------

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5
_WAIT_TIMEOUT = 0x102


def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


def _win_is_alive(pid: int) -> bool:
    import ctypes

    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid)
    if not handle:
        # Access denied: the process exists but belongs to someone else.
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        # An exited process stays openable while a handle to it is open (our
        # own Popen object holds one): its handle is then signaled.
        return kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
    finally:
        kernel32.CloseHandle(handle)


def _win_creation_time(pid: int) -> int | None:
    from ctypes import byref, wintypes

    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *(byref(t) for t in times)):
            return None
        created = times[0]
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def _win_taskkill(pid: int) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
