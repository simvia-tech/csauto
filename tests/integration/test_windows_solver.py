"""Real native runs of code_saturne on Windows, installed by its Windows installer.

Opt-in: set CSAUTO_WINDOWS_SOLVER_TESTS=1 on a Windows machine where code_saturne
is installed (csauto finds it under %LOCALAPPDATA%\\Programs\\code_saturne by
default, or set solver_bin through CSAUTO_WINDOWS_SOLVER_BIN). Each test takes
from a few seconds to a minute.
"""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404
import time
from pathlib import Path

import pytest

from csauto.cli import main
from csauto.execution import find_native_bin
from csauto.platform import IS_WINDOWS, is_dir_link, is_process_alive
from csauto.registry import STATUS_DONE, STATUS_FAILED, STATUS_RUNNING, load_registry
from csauto.runner import refresh_status
from csauto.solvers import get_solver_adapter

pytestmark = pytest.mark.skipif(
    not IS_WINDOWS or os.environ.get("CSAUTO_WINDOWS_SOLVER_TESTS") != "1",
    reason="set CSAUTO_WINDOWS_SOLVER_TESTS=1 on Windows with code_saturne installed",
)

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "single-case"
ADAPTER = get_solver_adapter("code_saturne") if IS_WINDOWS else None


def _campaign(study: Path, iterations: int, rows: int = 1) -> Path:
    """The single-case example as a native campaign of `rows` cases running `iterations` time steps."""
    for entry in EXAMPLE.iterdir():
        if entry.name in {"RUNS", "README.md", "csauto.toml"}:
            continue
        target = study / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
        else:
            shutil.copy(entry, target)
    lines = (study / "doe.csv").read_text(encoding="utf-8").splitlines()
    (study / "doe.csv").write_text("\n".join(lines[: rows + 1]) + "\n", encoding="utf-8")
    setup = study / "TEMPLATE" / "DATA" / "setup.xml"
    setup.write_text(
        setup.read_text(encoding="utf-8").replace(
            "<iterations>500</iterations>", f"<iterations>{iterations}</iterations>"
        ),
        encoding="utf-8",
    )
    config = 'solver = "code_saturne"\nruntime = "native"\n'
    if os.environ.get("CSAUTO_WINDOWS_SOLVER_BIN"):
        config += f"solver_bin = '{os.environ['CSAUTO_WINDOWS_SOLVER_BIN']}'\n"
    (study / "csauto.toml").write_text(config, encoding="utf-8")
    return study / "RUNS"


def _wait(runs: Path, until, timeout: float = 600.0) -> dict[str, dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = {row["case_id"]: row for row in refresh_status(runs, adapter=ADAPTER)}
        if until(rows):
            return rows
        time.sleep(2)
    pytest.fail(f"condition not reached in {timeout} s: {rows}")


def _solver_processes() -> int:
    out = subprocess.run(  # nosec B603 B607  # nosemgrep
        ["tasklist", "/FI", "IMAGENAME eq cs_solver.exe", "/NH"], capture_output=True, text=True, check=False
    ).stdout
    return sum(1 for line in out.splitlines() if line.lower().startswith("cs_solver.exe"))


def _launch(study: Path, monkeypatch, iterations: int, nprocs: int, rows: int = 1) -> Path:
    runs = _campaign(study, iterations, rows)
    monkeypatch.chdir(study)
    assert main(["prepare", "doe.csv", "TEMPLATE", "RUNS"]) == 0
    assert main(["run", "RUNS", "--n", str(nprocs), "--nt", "1", "--max-parallel", str(rows), "--no-doctor"]) == 0
    return runs


def test_code_saturne_is_found_without_configuration() -> None:
    found = find_native_bin(ADAPTER)
    assert found or os.environ.get("CSAUTO_WINDOWS_SOLVER_BIN"), (
        "code_saturne not found: install it or set CSAUTO_WINDOWS_SOLVER_BIN"
    )
    if found:
        assert Path(found).suffix.lower() == ".bat"


def test_a_campaign_runs_natively_with_mpi(tmp_path: Path, monkeypatch) -> None:
    runs = _launch(tmp_path, monkeypatch, iterations=20, nprocs=2, rows=2)

    rows = _wait(runs, lambda rows: not any(row["status"] == STATUS_RUNNING for row in rows.values()))

    assert {row["status"] for row in rows.values()} == {STATUS_DONE}
    assert {row["last_iter"] for row in rows.values()} == {20}
    for case_id in rows:
        assert (runs / case_id / ".csauto.exitcode").read_text(encoding="utf-8").strip() == "0"
    assert is_dir_link(runs / "MESH")  # a junction when symbolic links are refused


def test_kill_stops_every_process_of_the_run(tmp_path: Path, monkeypatch) -> None:
    before = _solver_processes()
    runs = _launch(tmp_path, monkeypatch, iterations=100000, nprocs=2)
    _wait(runs, lambda rows: (rows["case0001"].get("last_iter") or 0) > 0, timeout=120)
    pid = int(load_registry(runs)["case0001"]["pid"])
    assert _solver_processes() >= before + 2

    assert main(["kill", "RUNS", "case0001"]) == 0

    deadline = time.monotonic() + 30
    while (is_process_alive(pid) or _solver_processes() > before) and time.monotonic() < deadline:
        time.sleep(0.5)
    assert not is_process_alive(pid)
    assert _solver_processes() == before, "a cs_solver.exe outlived the kill"
    assert load_registry(runs)["case0001"]["status"] == STATUS_FAILED


def test_control_stop_ends_the_run_cleanly(tmp_path: Path, monkeypatch) -> None:
    runs = _launch(tmp_path, monkeypatch, iterations=100000, nprocs=1)
    _wait(runs, lambda rows: (rows["case0001"].get("last_iter") or 0) > 0, timeout=120)

    assert main(["control", "RUNS", "case0001", "stop"]) == 0

    rows = _wait(runs, lambda rows: rows["case0001"]["status"] != STATUS_RUNNING, timeout=120)
    assert rows["case0001"]["status"] == STATUS_DONE
    assert (runs / "case0001" / ".csauto.exitcode").read_text(encoding="utf-8").strip() == "0"
