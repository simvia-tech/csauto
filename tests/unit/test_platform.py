"""csauto.platform on the running OS, with real processes and files: runs, locks, links, memory."""

from __future__ import annotations

import subprocess  # nosec B404
import sys
import time
from pathlib import Path

import pytest

from csauto import _exitwrap
from csauto.platform import (
    IS_WINDOWS,
    available_memory_percent,
    exclusive_lock,
    is_dir_link,
    is_process_alive,
    link_dir,
    process_identity,
    remove_dir_link,
    replace_file,
    spawn_detached,
    terminate_tree,
    with_exit_code,
)

EXIT_FILE = ".csauto.exitcode"


def _run(tmp_path: Path, *command: str) -> int:
    proc = spawn_detached(with_exit_code(command, EXIT_FILE), cwd=tmp_path)
    proc.wait(timeout=30)
    return int((tmp_path / EXIT_FILE).read_text(encoding="utf-8"))


def _wait_dead(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_process_alive(pid):
            return True
        time.sleep(0.05)
    return False


def test_the_wrapper_records_success_and_failure(tmp_path: Path) -> None:
    assert _run(tmp_path, sys.executable, "-c", "pass") == 0
    assert _run(tmp_path, sys.executable, "-c", "raise SystemExit(3)") == 3


def test_the_wrapper_records_a_command_that_cannot_start(tmp_path: Path) -> None:
    assert _run(tmp_path, str(tmp_path / "no-such-solver")) == 127


def test_the_wrapper_ignores_modules_in_the_case_folder(tmp_path: Path) -> None:
    """The case folder is the working directory: a file there must not shadow a module the wrapper imports."""
    (tmp_path / "subprocess.py").write_text("raise SystemExit('shadowed')\n", encoding="utf-8")
    assert _run(tmp_path, sys.executable, "-c", "pass") == 0


@pytest.mark.skipif(IS_WINDOWS, reason="signals are POSIX")
def test_a_command_killed_by_a_signal_is_recorded_as_a_shell_would(tmp_path: Path) -> None:
    assert _run(tmp_path, sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)") == 137


def test_a_run_is_alive_until_stopped_with_everything_it_started(tmp_path: Path) -> None:
    # The wrapper starts a child that starts a grandchild, as code_saturne does (python -> mpiexec -> solver).
    pid_file = tmp_path / "grandchild.pid"
    grandchild = "import time; time.sleep(60)"
    child = (
        "import subprocess, sys, time;"
        f"p = subprocess.Popen([sys.executable, '-c', {grandchild!r}]);"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid));"
        "time.sleep(60)"
    )
    proc = spawn_detached(with_exit_code([sys.executable, "-c", child], EXIT_FILE), cwd=tmp_path)
    deadline = time.monotonic() + 10
    while not pid_file.is_file() or not pid_file.read_text():
        assert time.monotonic() < deadline, "grandchild never started"
        time.sleep(0.05)
    grandchild_pid = int(pid_file.read_text())

    identity = process_identity(proc.pid)
    assert is_process_alive(proc.pid, identity=identity)
    assert is_process_alive(grandchild_pid)

    terminate_tree(proc.pid, grace=1.0)
    proc.wait(timeout=10)
    assert _wait_dead(proc.pid)
    assert _wait_dead(grandchild_pid), "the grandchild survived the stop"


def test_an_unknown_pid_is_dead() -> None:
    proc = spawn_detached([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    pid = proc.pid
    del proc  # releases our handle on Windows, so the PID really is gone
    assert _wait_dead(pid)


def test_exclusive_lock_serializes_processes(tmp_path: Path) -> None:
    """A second process waits for the lock instead of entering the critical section at once."""
    lock = tmp_path / "registry.json.lock"
    marker = tmp_path / "entered"
    script = (
        "import sys; from pathlib import Path; from csauto.platform import exclusive_lock;"
        f"lock = exclusive_lock(Path({str(lock)!r})); lock.__enter__();"
        f"Path({str(marker)!r}).write_text('x'); lock.__exit__(None, None, None)"
    )
    root = Path(__file__).resolve().parents[2]
    with exclusive_lock(lock):
        proc = subprocess.Popen([sys.executable, "-c", script], cwd=root)  # nosec B603  # nosemgrep
        time.sleep(1.0)
        assert not marker.exists(), "the other process entered while the lock was held"
    proc.wait(timeout=30)
    assert marker.exists()


def test_replace_file_replaces_the_target(tmp_path: Path) -> None:
    source, target = tmp_path / "new.json", tmp_path / "registry.json"
    source.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    replace_file(source, target)
    assert target.read_text(encoding="utf-8") == "new"
    assert not source.exists()


def test_available_memory_is_a_share_when_known() -> None:
    share = available_memory_percent()
    assert share is None or 0.0 < share <= 100.0
    if sys.platform in ("linux", "win32"):
        assert share is not None


def test_a_dir_link_is_made_and_removed_without_touching_its_target(tmp_path: Path) -> None:
    """A symbolic link, or on Windows without the privilege a junction: removing it keeps the meshes."""
    target = tmp_path / "MESH"
    target.mkdir()
    (target / "mesh.med").write_text("mesh", encoding="utf-8")
    link = tmp_path / "RUNS" / "MESH"
    link.parent.mkdir()

    link_dir(link, target)
    assert is_dir_link(link)
    assert not is_dir_link(target)
    assert (link / "mesh.med").read_text(encoding="utf-8") == "mesh"

    remove_dir_link(link)
    assert not link.exists() and not is_dir_link(link)
    assert (target / "mesh.med").read_text(encoding="utf-8") == "mesh"


def test_the_wrapper_main_records_each_outcome(tmp_path: Path, monkeypatch, capsys) -> None:
    """The same cases as above, in this process, so coverage sees the wrapper's code."""
    monkeypatch.chdir(tmp_path)
    exit_file = tmp_path / EXIT_FILE

    assert _exitwrap.main([str(exit_file), sys.executable, "-c", "pass"]) == 0
    assert exit_file.read_text(encoding="utf-8") == "0\n"
    assert _exitwrap.main([str(exit_file), sys.executable, "-c", "raise SystemExit(5)"]) == 5
    assert exit_file.read_text(encoding="utf-8") == "5\n"
    assert _exitwrap.main([str(exit_file), str(tmp_path / "no-such-solver")]) == _exitwrap.CANNOT_START
    assert "cannot start" in capsys.readouterr().err
    assert _exitwrap.main([str(exit_file)]) == 2  # no command: usage
    assert "usage" in capsys.readouterr().err
    # An exit file that cannot be written does not hide the command's status.
    assert _exitwrap.main([str(tmp_path / "missing" / EXIT_FILE), sys.executable, "-c", "raise SystemExit(4)"]) == 4


@pytest.mark.skipif(IS_WINDOWS, reason="signals are POSIX")
def test_the_wrapper_main_records_a_signal_as_a_shell_would(tmp_path: Path) -> None:
    code = _exitwrap.main(
        [str(tmp_path / EXIT_FILE), sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
    )
    assert code == 143


@pytest.mark.skipif(IS_WINDOWS, reason="signals are POSIX")
def test_a_solver_ignoring_sigterm_does_not_outlive_the_stop(tmp_path: Path) -> None:
    pid_file = tmp_path / "solver.pid"
    stubborn = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    child = (
        "import subprocess, sys, time;"
        f"p = subprocess.Popen([sys.executable, '-c', {stubborn!r}]);"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid));"
        "p.wait()"
    )
    proc = spawn_detached(with_exit_code([sys.executable, "-c", child], EXIT_FILE), cwd=tmp_path)
    deadline = time.monotonic() + 10
    while not pid_file.is_file() or not pid_file.read_text():
        assert time.monotonic() < deadline, "solver never started"
        time.sleep(0.05)
    time.sleep(0.3)  # let it install its SIGTERM handler
    solver_pid = int(pid_file.read_text())

    terminate_tree(proc.pid, grace=1.0)
    proc.wait(timeout=10)

    assert _wait_dead(solver_pid), "the solver ignoring SIGTERM survived the stop"


def test_a_dir_link_works_with_shell_characters_in_its_path(tmp_path: Path) -> None:
    """No shell reads the paths: & and spaces are plain characters (cmd /c mklink would split on &)."""
    target = tmp_path / "R&D data" / "MESH"
    target.mkdir(parents=True)
    (target / "mesh.med").write_text("mesh", encoding="utf-8")
    link = tmp_path / "R&D data" / "RUNS" / "MESH"
    link.parent.mkdir()

    link_dir(link, target)

    assert is_dir_link(link)
    assert (link / "mesh.med").read_text(encoding="utf-8") == "mesh"


def test_a_batch_file_argument_cmd_would_misread_is_refused(monkeypatch) -> None:
    from csauto import platform

    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    with pytest.raises(ValueError, match=r"cmd\.exe"):
        with_exit_code([r"C:\code_saturne\bin\code_saturne.bat", "run", "--case", "a&calc.exe"], EXIT_FILE)
    # A program that is not a batch file gets its arguments as they are; spaces and parentheses are quoted safely.
    assert with_exit_code([r"C:\tools\solver.exe", "a&b"], EXIT_FILE)[-1] == "a&b"
    assert with_exit_code([r"C:\Program Files (x86)\cs\bin\code_saturne.bat", "run", "-n", "4"], EXIT_FILE)[-1] == "4"


@pytest.mark.parametrize(("returncode", "stops"), [(0, True), (128, True), (1, False)])
def test_taskkill_failing_on_part_of_the_tree_is_reported(monkeypatch, returncode: int, stops: bool) -> None:
    """Exit 128 is a wrapper already gone; any other failure may leave an MPI rank running."""
    import ctypes
    import types

    from csauto import platform

    monkeypatch.setattr(platform.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    kernel32 = types.SimpleNamespace(GetSystemDirectoryW=lambda _buf, _size: 0)
    monkeypatch.setattr(ctypes, "WinDLL", lambda _name: kernel32, raising=False)
    result = subprocess.CompletedProcess([], returncode, stdout="", stderr="ERROR: access denied")  # nosemgrep
    monkeypatch.setattr(platform.subprocess, "run", lambda *_a, **_kw: result)
    if stops:
        platform._win_taskkill(42)
    else:
        with pytest.raises(OSError, match="access denied"):
            platform._win_taskkill(42)
