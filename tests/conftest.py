from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from csauto.platform import IS_WINDOWS

# Tests spawn the CLI/serve command directly; without this, every such run
# would fire a real telemetry ping to the production endpoint. Set as a
# module-level env var (not a fixture) so it's also inherited by the
# `csauto serve` subprocesses tests spawn via subprocess.Popen(env=os.environ).
os.environ["CSAUTO_TELEMETRY_DISABLED"] = "1"


def _symlinks_supported() -> bool:
    """Windows creates symbolic links only for administrators and in Developer Mode."""
    with tempfile.TemporaryDirectory() as tmp:
        try:
            Path(tmp, "link").symlink_to(tmp, target_is_directory=True)
        except OSError:
            return False
    return True


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "symlink: creates symbolic links itself (skipped where the OS refuses them)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if _symlinks_supported():
        return
    skip = pytest.mark.skip(reason="this system refuses symbolic links (Windows without Developer Mode)")
    for item in items:
        if "symlink" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_docker_image_probe(request, monkeypatch) -> None:
    """Unit tests fake docker, so the image entrypoint lookup must not call the real one."""
    if "test_docker_solvers" not in request.node.nodeid and "test_image_entrypoint" not in request.node.name:
        monkeypatch.setattr("csauto.docker.image_entrypoint", lambda image, solver_bin: None)


@pytest.fixture(autouse=True)
def _host_memory_unknown(monkeypatch) -> None:
    """Launch slots must not depend on the RAM free on the test machine; memory tests set it themselves."""
    monkeypatch.setattr("csauto.runner.available_memory_percent", lambda: None)


@pytest.fixture()
def runs_dir(tmp_path: Path) -> Path:
    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    return runs_dir


def make_case(runs_dir: Path, case_id: str = "case0001") -> Path:
    case_dir = runs_dir / case_id
    (case_dir / "DATA").mkdir(parents=True, exist_ok=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    # csauto prepare writes one per case; it is how a folder is known to be a case.
    (case_dir / "doe_row.csv").write_text(f"case_id\n{case_id}\n", encoding="utf-8")
    return case_dir


def write_registry(runs_dir: Path, case_id: str, case_dir: Path, status: str = "PREPARED") -> None:
    data = {
        case_id: {
            "case_id": case_id,
            "path": str(case_dir),
            "status": status,
        }
    }
    (runs_dir / "registry.json").write_text(json.dumps(data, indent=2), encoding="utf-8")


def make_fake_program(path: Path) -> Path:
    """A solver executable that exits 0: a shell script, or on Windows a batch file (path + ".bat")."""
    if IS_WINDOWS:
        path = path.with_name(path.name + ".bat")
        path.write_text("@exit /b 0\r\n", encoding="utf-8")
        return path
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture()
def fake_program() -> callable:
    return make_fake_program


@pytest.fixture()
def case_factory() -> callable:
    return make_case


@pytest.fixture()
def registry_factory() -> callable:
    return write_registry
