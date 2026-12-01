"""Operating-system specific code: runs (start, watch, stop), file locks, memory, GUI display.

Everything that differs between POSIX and Windows lives here, so the rest of
csauto never tests `sys.platform` itself. POSIX relies on sessions, signals,
flock and procfs; Windows on process groups, the Win32 API (through ctypes,
to keep the core free of third-party dependencies), msvcrt locks and `taskkill`.
"""

from __future__ import annotations

import contextlib
import os
import signal
import stat
import subprocess  # nosec B404
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

IS_WINDOWS = sys.platform == "win32"
# Solver GUIs reach the screen through an X server (DISPLAY) everywhere but on
# Windows, where they open their window directly and scale to the display.
GUI_NEEDS_X_DISPLAY = not IS_WINDOWS

_EXIT_WRAPPER = Path(__file__).with_name("_exitwrap.py")
# Characters cmd.exe interprets in a batch file's command line, quoted or not.
_CMD_METACHARACTERS = frozenset('"%&|<>^\r\n')


def with_exit_code(command: Sequence[object], exit_file: str) -> list[str]:
    """`command` behind csauto's wrapper, which writes its exit status to `exit_file` when it ends.

    The wrapper runs with this interpreter, as a file and in isolated mode
    (-I: no PYTHON* variables, no script or current directory, no user site),
    so nothing in the case folder, its working directory, can shadow a module
    it imports. The command it starts still gets the full environment.

    On Windows a batch file (a solver.bat launcher) runs through cmd.exe, which reads
    characters such as & or % even in arguments Python quoted: a command holding
    one is refused (ValueError) rather than run as something else.
    """
    parts = [str(part) for part in command]
    if IS_WINDOWS and parts and Path(parts[0]).suffix.lower() in (".bat", ".cmd"):
        for part in parts:
            if _CMD_METACHARACTERS.intersection(part):
                raise ValueError(f"cmd.exe would misread this argument of {Path(parts[0]).name}: {part!r}")
    return [sys.executable, "-I", str(_EXIT_WRAPPER), exit_file, *parts]


def spawn_detached(command: Sequence[str], **popen_kwargs: Any) -> subprocess.Popen:
    """Start `command` in its own process group, so it outlives csauto and can be stopped as a whole.

    On Windows the process also gets no console window, and leaves the job
    object it would inherit when that job allows it: VS Code starts the server
    in a job that kills every process in it when the editor closes, which
    would stop the runs too. Its input is empty unless given: a run never
    reads the terminal csauto was started from.
    """
    popen_kwargs.setdefault("stdin", subprocess.DEVNULL)
    # Starting the caller's command is this function's job: the nosec/nosemgrep markers below are deliberate.
    if not IS_WINDOWS:
        return subprocess.Popen(command, start_new_session=True, **popen_kwargs)  # nosec B603  # nosemgrep
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **popen_kwargs)  # nosec B603  # nosemgrep
    except PermissionError:
        # The job forbids leaving it: start inside it rather than not at all.
        return subprocess.Popen(command, creationflags=flags, **popen_kwargs)  # nosec B603  # nosemgrep


@contextmanager
def exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Hold an exclusive lock on `lock_path` (created if missing) across processes, waiting for it.

    POSIX: flock on the whole file. Windows: msvcrt lock on its first byte,
    retried until free (msvcrt's own blocking mode gives up after 10 s).
    """
    with lock_path.open("a+") as handle:
        if IS_WINDOWS:
            import msvcrt

            handle.seek(0)
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def replace_file(source: Path, target: Path, attempts: int = 20) -> None:
    """os.replace, retried for a moment on Windows while another process has `target` open.

    Windows refuses to replace a file that a reader (another csauto process
    outside the lock, an antivirus, the search indexer) holds open, where POSIX
    lets the reader keep the old file.
    """
    for attempt in range(attempts):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not IS_WINDOWS or attempt == attempts - 1:
                raise
            time.sleep(0.05)


def link_dir(link: Path, target: Path) -> None:
    """Make `link` point to the directory `target`: a symbolic link, else on Windows a junction.

    Windows only lets administrators and Developer Mode create symbolic links;
    a junction needs no privilege and serves the same purpose for a local
    directory. It is made through the Win32 API (CPython's _winapi, as its own
    tests do), never through a shell, which would read characters such as &
    in the paths. Raises OSError when neither can be made (the caller copies).
    """
    try:
        link.symlink_to(target, target_is_directory=True)
        return
    except OSError:
        if not IS_WINDOWS:
            raise
    import _winapi

    create_junction = getattr(_winapi, "CreateJunction", None)
    if create_junction is None:
        raise OSError(f"cannot link {link} to {target}: no junction support in this Python")
    create_junction(str(Path(target).resolve()), str(link))
    if not _is_junction(link):
        raise OSError(f"cannot link {link} to {target}: the junction was not created")


def is_dir_link(path: Path) -> bool:
    """True for a symbolic link or a Windows junction, whether or not its target exists."""
    return path.is_symlink() or _is_junction(path)


def remove_dir_link(path: Path) -> None:
    """Remove a link made by link_dir, never what it points to."""
    if _is_junction(path):
        os.rmdir(path)  # removes the junction itself, its target is left alone
    else:
        path.unlink()


def _is_junction(path: Path) -> bool:
    if not IS_WINDOWS:
        return False
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return getattr(info, "st_reparse_tag", None) == stat.IO_REPARSE_TAG_MOUNT_POINT


# Programs Windows starts directly, when PATHEXT is not set.
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD"


def windows_program(path: Path) -> Path | None:
    """The file Windows can start for `path`: itself when its extension is in PATHEXT, else a sibling with one.

    A Python launcher without extension (bin/solver) is not a program for
    Windows: the batch file next to it (bin/solver.bat) is what runs it. None when there is nothing to start.
    """
    extensions = [ext.lower() for ext in os.environ.get("PATHEXT", _DEFAULT_PATHEXT).split(";") if ext]
    if path.suffix.lower() in extensions and path.is_file():
        return path
    for ext in extensions:
        sibling = path.with_name(path.name + ext)
        if sibling.is_file():
            return sibling
    return None


def windows_uninstall_locations(display_name_prefix: str) -> list[Path]:
    """InstallLocation of the programs listed in "Installed apps" whose name starts with the prefix.

    Per-user entries first, then machine-wide ones; entries without an
    InstallLocation (an MSI that does not set ARPINSTALLLOCATION) are left out.
    Empty on other systems.
    """
    if not IS_WINDOWS:
        return []
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    views = [
        (winreg.HKEY_CURRENT_USER, 0),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
        (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
    ]
    found: list[Path] = []
    for root, view in views:
        try:
            uninstall = winreg.OpenKey(root, key_path, 0, winreg.KEY_READ | view)
        except OSError:
            continue
        with uninstall:
            for index in range(winreg.QueryInfoKey(uninstall)[0]):
                try:
                    with winreg.OpenKey(uninstall, winreg.EnumKey(uninstall, index)) as entry:
                        name = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                        location = str(winreg.QueryValueEx(entry, "InstallLocation")[0]).strip()
                except OSError:
                    continue
                if name.lower().startswith(display_name_prefix.lower()) and location:
                    path = Path(location)
                    if path not in found:
                        found.append(path)
    return found


def available_memory_percent() -> float | None:
    """Share of the RAM available for new processes, or None when unknown (macOS)."""
    if IS_WINDOWS:
        return _win_available_memory_percent()
    try:
        fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines())
        return 100.0 * int(fields["MemAvailable"].split()[0]) / int(fields["MemTotal"].split()[0])
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        return None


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


def terminate_tree(pid: int, grace: float = 1.0) -> None:
    """Best-effort stop of a run: the process started by spawn_detached and everything it started.

    POSIX: SIGTERM to the process group, then SIGKILL to what is left of the
    group after `grace` seconds: a solver that ignores SIGTERM does not
    outlive the wrapper that started it.
    Windows: `taskkill /T /F` at once. A console program in a group of its
    own cannot be asked to stop from outside its console, so there is nothing
    gentler to try first; solvers have their own way to stop cleanly (the
    adapter's control actions). Raises OSError when the run is still there
    afterwards, so the caller does not record a stop that did not happen.
    """
    if IS_WINDOWS:
        _win_taskkill(pid)
        deadline = time.monotonic() + max(grace, 10.0)
        while is_process_alive(pid):
            if time.monotonic() > deadline:
                raise OSError(f"process {pid} is still running after taskkill")
            time.sleep(0.1)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        os.kill(pid, signal.SIGTERM)

    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        # The leader first: is_process_alive reaps it when it is our child,
        # so the group check below does not count it as a zombie member.
        if not is_process_alive(pid) and not _group_alive(pid):
            return
        time.sleep(0.1)

    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        os.kill(pid, signal.SIGKILL)


def _group_alive(pgid: int) -> bool:
    """Whether any process is left in the process group `pgid` (POSIX)."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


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


_TASKKILL_NOT_FOUND = 128


def _win_taskkill(pid: int) -> None:
    """`taskkill /T /F` on the run's tree; OSError when a process of it could not be stopped.

    A tree can be partly killed (the wrapper gone, an MPI rank left running),
    which terminate_tree's check of the wrapper alone would miss. taskkill is
    started by its full path: a bare name is also looked up in the current folder.
    """
    import ctypes

    # From Windows itself, not from SYSTEMROOT, which the environment can point anywhere.
    system_dir = ctypes.create_unicode_buffer(260)
    ctypes.WinDLL("kernel32").GetSystemDirectoryW(system_dir, len(system_dir))
    taskkill = Path(system_dir.value, "taskkill.exe")
    try:
        result = subprocess.run(  # nosec B603  # nosemgrep
            [str(taskkill), "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except subprocess.SubprocessError as exc:
        raise OSError(f"taskkill did not stop process {pid}: {exc}") from exc
    # 128: the wrapper had already exited, with nothing left to stop under it.
    if result.returncode not in (0, _TASKKILL_NOT_FOUND):
        message = (result.stderr or result.stdout).strip()
        raise OSError(f"taskkill could not stop every process of run {pid}: {message}")


def _win_available_memory_percent() -> float | None:
    import ctypes
    from ctypes import wintypes

    class MemoryStatusEx(ctypes.Structure):
        _fields_ = (
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        )

    status = MemoryStatusEx()
    status.dwLength = ctypes.sizeof(MemoryStatusEx)
    if not ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(status)) or not status.ullTotalPhys:
        return None
    return 100.0 * status.ullAvailPhys / status.ullTotalPhys
