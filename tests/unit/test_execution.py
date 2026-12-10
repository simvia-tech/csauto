from __future__ import annotations

from pathlib import Path

import pytest

from csauto.execution import (
    RUNTIME_DOCKER,
    RUNTIME_NATIVE,
    RUNTIME_SINGULARITY,
    RuntimeSelection,
    build_runtime_gui_command,
    build_runtime_run_command,
    check_shared_dir_symlinks,
    resolve_runtime,
)
from csauto.solvers.code_saturne import CodeSaturneAdapter


def test_resolve_runtime_auto_prefers_solver_bin(tmp_path: Path, monkeypatch, fake_program) -> None:
    saturne = fake_program(tmp_path / "code_saturne")
    monkeypatch.setattr("csauto.execution.shutil.which", lambda name: "/bin/docker" if name == "docker" else None)

    selection = resolve_runtime(
        runtime="auto",
        docker_image="img",
        solver_bin=str(saturne),
    )

    assert selection.runtime == RUNTIME_NATIVE
    assert selection.solver_bin == str(saturne.resolve())


def test_resolve_runtime_auto_uses_docker_when_no_hint(monkeypatch) -> None:
    monkeypatch.setattr(
        "csauto.execution.shutil.which",
        lambda name: "/bin/docker" if name == "docker" else None,
    )

    selection = resolve_runtime(runtime="auto", docker_image="img")
    assert selection.runtime == RUNTIME_DOCKER


def test_resolve_runtime_singularity_requires_image() -> None:
    with pytest.raises(ValueError):
        resolve_runtime(runtime="singularity", docker_image="img")


def test_build_runtime_run_command_native(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir()
    selection = RuntimeSelection(
        runtime=RUNTIME_NATIVE,
        docker_image="img",
        solver_bin="/opt/code_saturne/bin/code_saturne",
    )
    cmd = build_runtime_run_command(case_dir, nprocs=4, nt=2, selection=selection)
    # Every runtime starts inside the case folder, so the case is ".".
    assert cmd[:4] == ["/opt/code_saturne/bin/code_saturne", "run", "--case", "."]
    assert "-n" in cmd and cmd[cmd.index("-n") + 1] == "4"
    assert "--nt" in cmd and cmd[cmd.index("--nt") + 1] == "2"


def test_build_runtime_run_command_native_with_restart_args(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir()
    selection = RuntimeSelection(
        runtime=RUNTIME_NATIVE,
        docker_image="img",
        solver_bin="/opt/code_saturne/bin/code_saturne",
    )
    cmd = build_runtime_run_command(
        case_dir,
        nprocs=4,
        nt=2,
        selection=selection,
        run_args=["--restart", "--tmax", "12.5"],
    )
    assert cmd[-3:] == ["--restart", "--tmax", "12.5"]


def test_build_runtime_run_command_singularity_slurm_uses_cleanenv_and_env(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir()
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )
    cmd = build_runtime_run_command(
        case_dir,
        nprocs=4,
        nt=2,
        selection=selection,
        cleanenv=True,
        env_vars={"CS_MPIEXEC_OPTIONS": "--mca btl self,vader --bind-to none"},
    )
    assert cmd[:1] == ["/usr/bin/apptainer"]
    assert "--cleanenv" in cmd
    assert "--env" in cmd
    env_value = cmd[cmd.index("--env") + 1]
    assert env_value == "CS_MPIEXEC_OPTIONS=--mca btl self,vader --bind-to none"
    assert "/images/code_saturne.sif" in cmd
    assert cmd[-8:] == [
        "code_saturne",
        "run",
        "--case",
        ".",
        "-n",
        "4",
        "--nt",
        "2",
    ]
    assert "--pwd" in cmd and cmd[cmd.index("--pwd") + 1] == "/csauto/case0001"


def test_build_runtime_gui_command_native(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    (case_dir / "DATA").mkdir(parents=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    selection = RuntimeSelection(
        runtime=RUNTIME_NATIVE,
        docker_image="img",
        solver_bin="/opt/code_saturne/bin/code_saturne",
    )
    cmd = build_runtime_gui_command(case_dir, selection)
    assert cmd == ["/opt/code_saturne/bin/code_saturne", "gui", "DATA/setup.xml"]


def test_build_runtime_gui_command_singularity(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    case_dir = tmp_path / "case0001"
    (case_dir / "DATA").mkdir(parents=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )
    cmd = build_runtime_gui_command(case_dir, selection)
    container_case = "/csauto/case0001"
    assert cmd[:2] == ["/usr/bin/apptainer", "exec"]
    assert "--bind" in cmd
    assert f"{case_dir.parent.resolve()}:/csauto" in cmd
    assert "--pwd" in cmd
    assert container_case in cmd
    assert cmd[-4:] == ["/images/code_saturne.sif", "code_saturne", "gui", "DATA/setup.xml"]


def test_build_singularity_slurm_script_uses_stage_solver_finalize(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    (case_dir / "DATA").mkdir(parents=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )

    script = CodeSaturneAdapter().build_slurm_script(
        case_dir,
        nprocs=4,
        nt=2,
        selection=selection,
        run_args=["--parametric-args=--restart=RESU/001/checkpoint"],
        env_vars={
            "OMP_NUM_THREADS": "2",
            "CS_MPIEXEC_OPTIONS": "--mca btl self,vader --bind-to none",
        },
    )

    assert "code_saturne run -p" in script
    assert "--stage --initialize -n 4 --nt 2" in script
    assert "srun --ntasks=4 --cpus-per-task=2" in script
    assert "exec ./cs_solver --mpi" in script
    assert "--finalize" in script
    assert "--cleanenv" in script
    assert "CS_MPIEXEC_OPTIONS=--mca btl self,vader --bind-to none" in script
    assert "--env OMP_NUM_THREADS=2" in script
    assert "--parametric-args=--restart=RESU/001/checkpoint" in script
    assert "/images/code_saturne.sif" in script
    assert str(case_dir.resolve()) in script


@pytest.mark.symlink
def test_check_shared_dir_symlinks_native_is_always_ok(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    outside = tmp_path / "study" / "MESH"
    outside.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(outside, target_is_directory=True)

    check_shared_dir_symlinks(runs_dir, RUNTIME_NATIVE, ("MESH", "POST"))


def test_check_shared_dir_symlinks_no_symlink_is_ok_for_containers(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    (runs_dir / "MESH").mkdir(parents=True)

    check_shared_dir_symlinks(runs_dir, RUNTIME_DOCKER, ("MESH", "POST"))
    check_shared_dir_symlinks(runs_dir, RUNTIME_SINGULARITY, ("MESH", "POST"))


@pytest.mark.symlink
def test_check_shared_dir_symlinks_inside_runs_dir_is_ok_for_containers(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    real_mesh = runs_dir / "_MESH_real"
    real_mesh.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(real_mesh, target_is_directory=True)

    check_shared_dir_symlinks(runs_dir, RUNTIME_DOCKER, ("MESH", "POST"))


@pytest.mark.parametrize("runtime", [RUNTIME_DOCKER, RUNTIME_SINGULARITY])
@pytest.mark.symlink
def test_check_shared_dir_symlinks_outside_runs_dir_is_ok_for_containers(tmp_path: Path, runtime: str) -> None:
    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    outside = tmp_path / "study" / "MESH"
    outside.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(outside, target_is_directory=True)

    check_shared_dir_symlinks(runs_dir, runtime, ("MESH", "POST"))


@pytest.mark.parametrize("runtime", [RUNTIME_DOCKER, RUNTIME_SINGULARITY])
@pytest.mark.symlink
def test_check_shared_dir_symlinks_raises_for_broken_symlink(tmp_path: Path, runtime: str) -> None:
    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    (runs_dir / "MESH").symlink_to(tmp_path / "gone", target_is_directory=True)

    with pytest.raises(RuntimeError, match="does not exist"):
        check_shared_dir_symlinks(runs_dir, runtime, ("MESH", "POST"))


@pytest.mark.symlink
def test_shared_dir_symlink_mounts_lists_outside_targets(tmp_path: Path) -> None:
    from csauto.execution import shared_dir_symlink_mounts

    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    mesh = tmp_path / "study" / "MESH"
    post = tmp_path / "study" / "POST"
    mesh.mkdir(parents=True)
    post.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(mesh, target_is_directory=True)
    (runs_dir / "POST").symlink_to(post, target_is_directory=True)

    mounts = shared_dir_symlink_mounts(runs_dir, ("MESH", "POST"), {"MESH"})

    assert (mesh.resolve(), True) in mounts
    assert (post.resolve(), False) in mounts


@pytest.mark.symlink
def test_shared_dir_symlink_mounts_ignores_real_dirs_and_internal_links(tmp_path: Path) -> None:
    from csauto.execution import shared_dir_symlink_mounts

    runs_dir = tmp_path / "RUNS"
    real_mesh = runs_dir / "_MESH_real"
    real_mesh.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(real_mesh, target_is_directory=True)
    (runs_dir / "POST").mkdir()

    assert shared_dir_symlink_mounts(runs_dir, ("MESH", "POST"), {"MESH"}) == []


@pytest.mark.symlink
def test_build_runtime_run_command_singularity_binds_symlinked_shared_dirs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    case_dir = runs_dir / "case0001"
    case_dir.mkdir(parents=True)
    mesh = tmp_path / "study" / "MESH"
    mesh.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(mesh, target_is_directory=True)
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )

    cmd = build_runtime_run_command(case_dir, 2, 1, selection)

    joined = " ".join(cmd)
    assert f"--bind {mesh.resolve()}:{mesh.resolve()}:ro" in joined


@pytest.mark.symlink
def test_build_singularity_slurm_script_binds_symlinked_shared_dirs(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    case_dir = runs_dir / "case0001"
    (case_dir / "DATA").mkdir(parents=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    mesh = tmp_path / "study" / "MESH"
    mesh.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(mesh, target_is_directory=True)
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )

    script = CodeSaturneAdapter().build_slurm_script(case_dir, nprocs=2, nt=1, selection=selection)

    assert f"--bind {mesh.resolve()}:{mesh.resolve()}:ro" in script


@pytest.mark.symlink
def test_build_runtime_gui_command_singularity_mounts_shared_dir_symlinks(tmp_path: Path, monkeypatch) -> None:
    """The GUI must see the same shared dirs as a run, or symlinked meshes break inside the container."""
    monkeypatch.delenv("DISPLAY", raising=False)
    runs_dir = tmp_path / "RUNS"
    case_dir = runs_dir / "case0001"
    (case_dir / "DATA").mkdir(parents=True)
    (case_dir / "DATA" / "setup.xml").write_text("<root/>", encoding="utf-8")
    mesh = tmp_path / "study" / "MESH"
    post = tmp_path / "study" / "POST"
    mesh.mkdir(parents=True)
    post.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(mesh, target_is_directory=True)
    (runs_dir / "POST").symlink_to(post, target_is_directory=True)
    selection = RuntimeSelection(
        runtime=RUNTIME_SINGULARITY,
        docker_image="img",
        singularity_bin="/usr/bin/apptainer",
        singularity_image="/images/code_saturne.sif",
    )

    cmd = build_runtime_gui_command(case_dir, selection)

    assert f"{mesh.resolve()}:{mesh.resolve()}:ro" in cmd
    assert f"{post.resolve()}:{post.resolve()}" in cmd


@pytest.mark.symlink
def test_check_shared_dir_symlinks_refuses_targets_under_the_container_root(tmp_path: Path) -> None:
    runs_dir = tmp_path / "RUNS"
    runs_dir.mkdir()
    mesh = tmp_path / "data" / "MESH"
    mesh.mkdir(parents=True)
    (runs_dir / "MESH").symlink_to(mesh)
    with pytest.raises(RuntimeError, match="collides with the campaign mount point"):
        check_shared_dir_symlinks(runs_dir, RUNTIME_DOCKER, ("MESH",), container_root=str(mesh.parent.resolve()))
    check_shared_dir_symlinks(runs_dir, RUNTIME_DOCKER, ("MESH",), container_root="/csauto")


# ---------------------------------------------------------------------------
# Finding the native solver (Windows installers do not touch PATH)
# ---------------------------------------------------------------------------


def _windows_install(root: Path, version: str) -> Path:
    bin_dir = root / "Programs" / "code_saturne" / version / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "code_saturne").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    bat = bin_dir / "code_saturne.bat"
    bat.write_text("@echo off\n", encoding="utf-8")
    return bat


def test_windows_program_prefers_the_batch_file_beside_a_script(tmp_path: Path, monkeypatch) -> None:
    from csauto.platform import windows_program

    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    bat = _windows_install(tmp_path, "9.0.2")
    script = bat.with_suffix("")
    assert windows_program(script) == bat
    assert windows_program(bat) == bat
    lonely = tmp_path / "run_tool"
    lonely.write_text("", encoding="utf-8")
    assert windows_program(lonely) is None


def test_a_configured_script_resolves_to_its_batch_file_on_windows(tmp_path: Path, monkeypatch) -> None:
    from csauto import execution

    monkeypatch.setattr(execution, "IS_WINDOWS", True)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    bat = _windows_install(tmp_path, "9.0.2")
    adapter = CodeSaturneAdapter()
    assert execution.resolve_solver_bin(str(bat.with_suffix("")), adapter) == str(bat.resolve())
    lonely = tmp_path / "code_saturne"
    lonely.write_text("", encoding="utf-8")
    with pytest.raises(PermissionError, match="Not a program Windows can start"):
        execution.resolve_solver_bin(str(lonely), adapter)


def test_code_saturne_installations_are_listed_newest_first(tmp_path: Path, monkeypatch) -> None:
    from csauto.solvers import code_saturne

    monkeypatch.setattr(code_saturne, "IS_WINDOWS", True)
    monkeypatch.setattr(code_saturne, "windows_uninstall_locations", lambda _prefix: [tmp_path / "custom"])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("ProgramFiles", raising=False)
    for version in ("8.3.1", "9.0.10", "9.0.2"):
        _windows_install(tmp_path, version)

    candidates = CodeSaturneAdapter().native_bin_candidates()

    assert candidates[0] == tmp_path / "custom" / "bin" / "code_saturne.bat"  # listed in "Installed apps"
    assert [path.parent.parent.name for path in candidates[1:]] == ["9.0.10", "9.0.2", "8.3.1"]


def test_a_newer_machine_wide_code_saturne_wins_over_an_older_per_user_one(tmp_path: Path, monkeypatch) -> None:
    from csauto.solvers import code_saturne

    monkeypatch.setattr(code_saturne, "IS_WINDOWS", True)
    monkeypatch.setattr(code_saturne, "windows_uninstall_locations", lambda _prefix: [])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "machine"))
    _windows_install(tmp_path / "user", "9.0.2")
    (tmp_path / "machine" / "code_saturne" / "9.1.0" / "bin").mkdir(parents=True)

    candidates = CodeSaturneAdapter().native_bin_candidates()

    assert [path.parent.parent.name for path in candidates] == ["9.1.0", "9.0.2"]


def test_code_saturne_has_no_installation_folders_outside_windows(monkeypatch) -> None:
    from csauto.solvers import code_saturne

    monkeypatch.setattr(code_saturne, "IS_WINDOWS", False)
    assert CodeSaturneAdapter().native_bin_candidates() == []


def test_code_aster_looks_for_the_msi_wrapper(tmp_path: Path, monkeypatch) -> None:
    from csauto.solvers import code_aster
    from csauto.solvers.code_aster import CodeAsterAdapter

    monkeypatch.setattr(code_aster, "IS_WINDOWS", True)
    monkeypatch.setattr(code_aster, "windows_uninstall_locations", lambda _prefix: [tmp_path / "custom"])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "machine"))

    candidates = CodeAsterAdapter().native_bin_candidates()

    assert candidates == [
        tmp_path / "custom" / "bin" / "run_aster.bat",
        tmp_path / "user" / "code_aster" / "bin" / "run_aster.bat",
        tmp_path / "machine" / "code_aster" / "bin" / "run_aster.bat",
    ]
    monkeypatch.setattr(code_aster, "IS_WINDOWS", False)
    assert CodeAsterAdapter().native_bin_candidates() == []


def test_the_native_runtime_finds_an_installation_outside_path(tmp_path: Path, monkeypatch) -> None:
    from csauto import execution

    bat = _windows_install(tmp_path, "9.0.2")
    adapter = CodeSaturneAdapter()
    monkeypatch.setattr("csauto.execution.shutil.which", lambda _name: None)
    monkeypatch.setattr(type(adapter), "native_bin_candidates", lambda self: [tmp_path / "missing.bat", bat])

    assert execution.find_native_bin(adapter) == str(bat)
    selection = execution.resolve_runtime(runtime="native", adapter=adapter)
    assert selection.solver_bin == str(bat)
