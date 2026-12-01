from __future__ import annotations

import os
import shutil
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .docker import build_gui_command, build_run_command
from .platform import IS_WINDOWS, is_dir_link, windows_program

if TYPE_CHECKING:
    from .solvers.base import SolverAdapter

RUNTIME_AUTO = "auto"
RUNTIME_DOCKER = "docker"
RUNTIME_SINGULARITY = "singularity"
RUNTIME_NATIVE = "native"
RUNTIME_CHOICES = {RUNTIME_AUTO, RUNTIME_DOCKER, RUNTIME_SINGULARITY, RUNTIME_NATIVE}


@dataclass(frozen=True)
class RuntimeSelection:
    runtime: str
    docker_image: str
    solver_bin: str | None = None
    singularity_image: str | None = None
    singularity_bin: str | None = None


def _default_adapter() -> SolverAdapter:
    from .solvers import get_solver_adapter

    return get_solver_adapter(None)


def normalize_runtime(runtime: str | None) -> str:
    """Normalize and validate a runtime string, defaulting to 'auto'."""
    value = (runtime or RUNTIME_AUTO).strip().lower()
    if value not in RUNTIME_CHOICES:
        choices = ", ".join(sorted(RUNTIME_CHOICES))
        raise ValueError(f"Unknown runtime: {runtime!r}. Choices: {choices}")
    return value


def _resolve_executable(name_or_path: str) -> str | None:
    """Resolve an executable by path or PATH lookup. Returns None if not found."""
    if not name_or_path:
        return None
    path = Path(name_or_path).expanduser()
    if path.is_file():
        if IS_WINDOWS:
            program = windows_program(path)
            if program is None:
                raise PermissionError(f"Not a program Windows can start (no .exe, .bat or .cmd): {path}")
            return str(program.resolve())
        if not os.access(path, os.X_OK):
            raise PermissionError(f"File is not executable: {path}")
        return str(path.resolve())
    return shutil.which(name_or_path)


def find_native_bin(adapter: SolverAdapter) -> str | None:
    """The solver's native executable: native_bin_name in PATH, else the adapter's first installation found.

    On Windows shutil.which only matches PATHEXT programs: solver.bat, never the
    script without extension beside it.
    """
    found = shutil.which(adapter.native_bin_name)
    if found:
        return found
    for candidate in adapter.native_bin_candidates():
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_solver_bin(solver_bin: str | None, adapter: SolverAdapter) -> str | None:
    """The configured native solver binary, else the one find_native_bin finds."""
    if solver_bin:
        resolved = _resolve_executable(solver_bin)
        if resolved:
            return resolved
        raise FileNotFoundError(f"{adapter.native_bin_name} executable not found: {solver_bin}")
    return find_native_bin(adapter)


def resolve_singularity_bin(singularity_bin: str | None) -> str | None:
    """Resolve the apptainer/singularity binary, trying both names in PATH."""
    if singularity_bin:
        resolved = _resolve_executable(singularity_bin)
        if resolved:
            return resolved
        raise FileNotFoundError(f"singularity/apptainer executable not found: {singularity_bin}")
    for name in ("apptainer", "singularity"):
        resolved = shutil.which(name)
        if resolved:
            return resolved
    return None


def resolve_singularity_image(singularity_image: str | None) -> str | None:
    """Resolve a singularity image path or URI, validating existence for local files."""
    if not singularity_image:
        return None
    image = str(singularity_image).strip()
    if not image:
        return None
    if "://" in image:
        return image
    path = Path(image).expanduser()
    if not path.exists():
        raise FileNotFoundError(f"Singularity image not found: {path}")
    return str(path.resolve())


def resolve_runtime(
    runtime: str | None,
    docker_image: str | None = None,
    solver_bin: str | None = None,
    singularity_image: str | None = None,
    singularity_bin: str | None = None,
    adapter: SolverAdapter | None = None,
) -> RuntimeSelection:
    """Select and validate an execution backend (docker/native/singularity/auto).

    `docker_image` defaults to the adapter's image. Auto mode only considers
    the runtimes the adapter supports; asking for another one is an error.
    """
    adapter = adapter or _default_adapter()
    selected = normalize_runtime(runtime)
    bin_name = adapter.native_bin_name
    docker_image = docker_image or adapter.default_docker_image
    supported = adapter.supported_runtimes
    if selected != RUNTIME_AUTO and selected not in supported:
        choices = ", ".join(sorted(supported))
        raise ValueError(f"Solver {adapter.name!r} does not support the {selected} runtime (supported: {choices}).")

    def native_selection(bin_hint: str | None) -> RuntimeSelection:
        resolved = resolve_solver_bin(bin_hint, adapter)
        if not resolved:
            raise FileNotFoundError(f"{bin_name} executable not found in PATH or in a known installation folder.")
        return RuntimeSelection(
            runtime=RUNTIME_NATIVE,
            docker_image=docker_image,
            solver_bin=resolved,
        )

    def singularity_selection() -> RuntimeSelection:
        image = resolve_singularity_image(singularity_image)
        if not image:
            raise ValueError("singularity_image required for singularity runtime.")
        sbin = resolve_singularity_bin(singularity_bin)
        if not sbin:
            raise FileNotFoundError("apptainer/singularity executable not found in PATH.")
        return RuntimeSelection(
            runtime=RUNTIME_SINGULARITY,
            docker_image=docker_image,
            singularity_image=image,
            singularity_bin=sbin,
        )

    def docker_selection() -> RuntimeSelection:
        if not shutil.which("docker"):
            raise FileNotFoundError("docker executable not found in PATH.")
        return RuntimeSelection(runtime=RUNTIME_DOCKER, docker_image=docker_image)

    if selected == RUNTIME_DOCKER:
        return docker_selection()
    if selected == RUNTIME_NATIVE:
        return native_selection(solver_bin)
    if selected == RUNTIME_SINGULARITY:
        return singularity_selection()

    # AUTO mode, among the runtimes the adapter supports:
    if solver_bin and RUNTIME_NATIVE in supported:
        return native_selection(solver_bin)
    if singularity_image and RUNTIME_SINGULARITY in supported:
        return singularity_selection()
    if shutil.which("docker") and RUNTIME_DOCKER in supported and docker_image:
        return RuntimeSelection(runtime=RUNTIME_DOCKER, docker_image=docker_image)
    resolved_native = resolve_solver_bin(None, adapter) if RUNTIME_NATIVE in supported else None
    if resolved_native:
        return RuntimeSelection(
            runtime=RUNTIME_NATIVE,
            docker_image=docker_image,
            solver_bin=resolved_native,
        )
    raise FileNotFoundError(
        f"No execution backend available for {adapter.name} ({', '.join(sorted(supported))}). "
        "Configure runtime/solver_bin/singularity_image/docker_image in csauto.toml."
    )


def shared_dir_symlink_mounts(
    runs_dir: Path,
    shared_dirs: Sequence[str],
    readonly_dirs: Collection[str] = (),
) -> list[tuple[Path, bool]]:
    """(target, readonly) pairs for shared dirs that are symlinks out of `runs_dir`.

    Container runtimes only bind-mount `runs_dir`; these targets must be
    bind-mounted additionally, at the same absolute path, so the symlinks
    stored inside `runs_dir` resolve identically inside the container.
    """
    mounts: list[tuple[Path, bool]] = []
    resolved_runs_dir = runs_dir.resolve()
    for name in shared_dirs:
        shared_dir = runs_dir / name
        if not is_dir_link(shared_dir):
            continue
        target = shared_dir.resolve()
        if target == resolved_runs_dir or resolved_runs_dir in target.parents:
            continue
        mounts.append((target, name in readonly_dirs))
    return mounts


def check_shared_dir_symlinks(
    runs_dir: Path, runtime: str, shared_dirs: Sequence[str], container_root: str | None = None
) -> None:
    """Raise if a symlinked shared dir cannot be made visible inside a container.

    Symlink targets outside `runs_dir` are bind-mounted into containers at the
    same absolute path (see `shared_dir_symlink_mounts`), so they are fine as
    long as the target exists; only a broken symlink is unrecoverable.
    """
    if runtime not in (RUNTIME_DOCKER, RUNTIME_SINGULARITY):
        return
    for target, _readonly in shared_dir_symlink_mounts(runs_dir, shared_dirs):
        if container_root and (target == Path(container_root) or Path(container_root) in target.parents):
            raise RuntimeError(
                f"{target} is mounted at its own path inside the {runtime} container, which collides with "
                f"the campaign mount point {container_root}. Move it, or prepare with mesh_mode=copy."
            )
        if not target.is_dir():
            raise RuntimeError(
                f"{runs_dir} contains a shared-dir symlink to {target}, which does not exist, "
                f"so it cannot be mounted into the {runtime} container. Fix the symlink target "
                "or re-run `csauto prepare` with mesh_mode=copy."
            )


def singularity_paths(case_dir: Path, container_root: str) -> tuple[Path, str, str]:
    """Return (runs_root, container_root, container_case) for singularity mounts."""
    runs_root = case_dir.parent.resolve()
    container_case = f"{container_root}/{case_dir.name}"
    return runs_root, container_root, container_case


def singularity_shell_exec_prefix(pwd_var: str, env_flags_str: str, extra_binds: Sequence[str] = ()) -> list[str]:
    """Build the shell-variable apptainer exec prefix used in Slurm scripts."""
    parts = [
        '"$APPTAINER_BIN"',
        "exec",
        "--cleanenv",
        "--bind",
        '"$RUNS_ROOT:$CONTAINER_ROOT"',
        *(part for bind in extra_binds for part in ("--bind", bind)),
        "--pwd",
        f'"{pwd_var}"',
    ]
    if env_flags_str:
        parts.append(env_flags_str)
    parts.append('"$IMAGE"')
    return parts


def solver_command(adapter: SolverAdapter, binary: str, args: Sequence[str], *, in_container: bool) -> list[str]:
    """The solver's own command, behind the adapter's container setup when it has one."""
    if in_container and adapter.container_setup:
        if not binary:
            raise ValueError(f"{adapter.name}: container_setup needs a container_bin_name to run after it.")
        return ["bash", "-c", f'{adapter.container_setup} && exec "$0" "$@"', binary, *args]
    return [binary, *args]


def _singularity_prefix(case_dir: Path, selection: RuntimeSelection, adapter: SolverAdapter) -> list[str]:
    """`apptainer exec` with the campaign mounted and the case as working directory."""
    if not selection.singularity_bin or not selection.singularity_image:
        raise ValueError("Incomplete singularity configuration.")
    if not adapter.container_bin_name:
        raise ValueError(f"{adapter.name}: the singularity runtime needs a container_bin_name.")
    runs_root, container_root, container_case = singularity_paths(case_dir, adapter.container_root)
    cmd = [selection.singularity_bin, "exec", "--bind", f"{runs_root}:{container_root}", "--pwd", container_case]
    for target, readonly in shared_dir_symlink_mounts(
        runs_root, adapter.shared_dir_names, adapter.readonly_shared_dir_names
    ):
        cmd.extend(["--bind", f"{target}:{target}:ro" if readonly else f"{target}:{target}"])
    return cmd


def build_runtime_run_command(
    case_dir: Path,
    nprocs: int,
    nt: int,
    selection: RuntimeSelection,
    cidfile: Path | None = None,
    run_args: Sequence[str] | None = None,
    cleanenv: bool = False,
    env_vars: Mapping[str, str] | None = None,
    adapter: SolverAdapter | None = None,
) -> list[str]:
    """Build the command list to launch a solver run for the given runtime.

    Every runtime starts the command inside the case folder: the runner's
    working directory for native runs, `-w` for docker, `--pwd` for apptainer.
    """
    adapter = adapter or _default_adapter()
    args = adapter.run_argv(case_dir, nprocs, nt, run_args)
    if selection.runtime == RUNTIME_DOCKER:
        return build_run_command(
            case_dir,
            selection.docker_image,
            args,
            cidfile=cidfile,
            env_vars=env_vars,
            adapter=adapter,
        )
    if selection.runtime == RUNTIME_NATIVE:
        if not selection.solver_bin:
            raise ValueError("solver_bin required for native runtime.")
        return solver_command(adapter, selection.solver_bin, args, in_container=False)
    if selection.runtime == RUNTIME_SINGULARITY:
        cmd = _singularity_prefix(case_dir, selection, adapter)
        if cleanenv:
            cmd.append("--cleanenv")
        for key, value in sorted((env_vars or {}).items()):
            cmd.extend(["--env", f"{key}={value}"])
        cmd.append(str(selection.singularity_image))
        cmd.extend(solver_command(adapter, adapter.container_bin_name, args, in_container=True))
        return cmd
    raise ValueError(f"Unsupported runtime: {selection.runtime}")


def build_runtime_gui_command(
    case_dir: Path,
    selection: RuntimeSelection,
    adapter: SolverAdapter | None = None,
    gui_env: Mapping[str, str] | None = None,
) -> list[str]:
    """Build the command list to open the solver GUI, started inside the case folder.

    `gui_env` entries reach the docker container through `-e` flags; the other
    runtimes inherit them from the spawned process environment.
    """
    adapter = adapter or _default_adapter()
    setup_path = adapter.find_setup_file(case_dir)
    try:
        setup_rel = setup_path.relative_to(case_dir).as_posix()
    except ValueError:
        setup_rel = setup_path.name
    args = adapter.gui_argv(setup_rel)
    if selection.runtime == RUNTIME_DOCKER:
        return build_gui_command(case_dir, selection.docker_image, args, adapter=adapter, extra_env=gui_env)
    if selection.runtime == RUNTIME_NATIVE:
        if not selection.solver_bin:
            raise ValueError("solver_bin required for native runtime.")
        return solver_command(adapter, selection.solver_bin, args, in_container=False)
    if selection.runtime == RUNTIME_SINGULARITY:
        cmd = _singularity_prefix(case_dir, selection, adapter)
        if os.environ.get("DISPLAY") and Path("/tmp/.X11-unix").exists():
            cmd.extend(["--bind", "/tmp/.X11-unix:/tmp/.X11-unix"])
        cmd.append(str(selection.singularity_image))
        cmd.extend(solver_command(adapter, adapter.container_bin_name, args, in_container=True))
        return cmd
    raise ValueError(f"open_gui not available for runtime {selection.runtime}")
