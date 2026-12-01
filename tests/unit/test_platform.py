"""Real processes through csauto.platform: the exit-code wrapper, liveness and stopping, on the running OS."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from csauto.platform import (
    IS_WINDOWS,
    is_process_alive,
    process_identity,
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
