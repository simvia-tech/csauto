from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .execution import find_native_bin, resolve_solver_bin
from .pathutil import is_within_root
from .platform import GUI_NEEDS_X_DISPLAY
from .registry import STATUS_PENDING, STATUS_RUNNING, campaign_case_dirs, load_registry


@dataclass
class DoctorItem:
    level: str  # ok, warn, fail
    message: str


def _default_adapter():
    from .solvers import get_solver_adapter

    return get_solver_adapter(None)


_WEB_DEPS = ("fastapi", "uvicorn", "pydantic")


def _check_web_deps(add: object) -> None:
    """Check availability of optional web dependencies."""
    import importlib

    missing: list[str] = []
    for mod in _WEB_DEPS:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        add("warn", f"web dependencies missing: {', '.join(missing)} (csauto serve will not work)")
    else:
        add("ok", "web dependencies available (fastapi, uvicorn, pydantic)")


def run_doctor(
    runs_dir: Path,
    require_docker: bool = False,
    require_singularity: bool = False,
    check_display: bool = True,
    require_write: bool = True,
    check_setup: bool = True,
    runtime: str | None = None,
    solver_bin: str | None = None,
    singularity_image: str | None = None,
    singularity_bin: str | None = None,
    adapter=None,
) -> list[DoctorItem]:
    adapter = adapter or _default_adapter()
    items: list[DoctorItem] = []

    def add(level: str, message: str) -> None:
        items.append(DoctorItem(level=level, message=message))

    if not runs_dir.is_dir():
        add("fail", f"runs_dir not found: {runs_dir}")
        return items

    if require_write and not os.access(runs_dir, os.W_OK):
        add("fail", f"no write permission on {runs_dir}")
    else:
        add("ok", f"write OK: {runs_dir}")

    case_dirs = campaign_case_dirs(runs_dir)
    if not case_dirs:
        add("fail", "no case found (run csauto prepare first)")
    else:
        add("ok", f"{len(case_dirs)} cases detected")

    if check_setup and case_dirs:
        items.extend(
            adapter.doctor_checks(
                runs_dir,
                case_dirs,
                runtime=runtime,
                solver_bin=solver_bin,
                singularity_image=singularity_image,
                singularity_bin=singularity_bin,
            )
        )

    add("ok", f"solver {adapter.name}: panels {', '.join(adapter.dashboard_panels)}")
    capability_names = sorted(adapter.capabilities)
    add("ok", f"solver {adapter.name}: capabilities {', '.join(capability_names) if capability_names else 'none'}")
    if adapter.control_actions:
        actions = ", ".join(a.name + (f" <{a.value_label}>" if a.value_label else "") for a in adapter.control_actions)
        add("ok", f"solver {adapter.name}: control actions {actions}")

    solver_bin_name = adapter.native_bin_name
    _rt = (runtime or "auto").strip().lower()
    supported = adapter.supported_runtimes
    add("ok", f"solver {adapter.name}: runtimes {', '.join(sorted(supported))}")
    if _rt != "auto" and _rt not in supported:
        add("fail", f"solver {adapter.name} does not support the {_rt} runtime")
    # Override legacy flags with explicit runtime when provided
    if runtime:
        require_docker = _rt == "docker"
        require_singularity = _rt == "singularity"

    if require_docker or _rt == "docker":
        if not shutil.which("docker"):
            add("fail", "docker not found in PATH")
        else:
            add("ok", "docker available")
    elif require_singularity or _rt == "singularity":
        _sing_bin = singularity_bin or ""
        if _sing_bin:
            _sing_path = Path(_sing_bin).expanduser()
            if _sing_path.is_file() and os.access(_sing_path, os.X_OK):
                add("ok", f"singularity binary: {_sing_path}")
            else:
                add("fail", f"singularity binary not found or not executable: {_sing_bin}")
        elif shutil.which("apptainer") or shutil.which("singularity"):
            add("ok", "apptainer/singularity available")
        else:
            add("fail", "apptainer/singularity not found in PATH")
        if singularity_image:
            _img = singularity_image.strip()
            if "://" in _img:
                add("ok", f"singularity image: {_img} (remote URI, not checked)")
            elif Path(_img).expanduser().exists():
                add("ok", f"singularity image: {_img}")
            else:
                add("fail", f"singularity image not found: {_img}")
        else:
            add("warn", "singularity_image not configured")
    elif _rt in ("native",):
        _bin = solver_bin or ""
        if _bin:
            try:
                _resolved = resolve_solver_bin(_bin, adapter)
            except (OSError, ValueError):
                _resolved = None
            if _resolved:
                add("ok", f"{solver_bin_name} binary: {Path(_bin).expanduser()}")
            else:
                add("fail", f"{solver_bin_name} binary not found or not executable: {_bin}")
        elif shutil.which(solver_bin_name):
            add("ok", f"{solver_bin_name} found in PATH")
        elif _found_bin := find_native_bin(adapter):
            add("ok", f"{solver_bin_name} found: {_found_bin}")
        else:
            add("fail", f"{solver_bin_name} not found in PATH and solver_bin not configured")
    else:
        # auto or unknown: best-effort
        _found: list[str] = []
        if find_native_bin(adapter) or (solver_bin and Path(solver_bin).expanduser().is_file()):
            _found.append("native")
        if shutil.which("docker"):
            _found.append("docker")
        if shutil.which("apptainer") or shutil.which("singularity"):
            _found.append("singularity")
        _found = [name for name in _found if name in supported]
        if _found:
            add("ok", f"available runtimes: {', '.join(_found)}")
        else:
            add("warn", f"no runtime found for {adapter.name} ({solver_bin_name}, docker, apptainer/singularity)")

    if check_display and GUI_NEEDS_X_DISPLAY and "gui" in adapter.capabilities:
        display = os.environ.get("DISPLAY")
        if not display:
            add("warn", "DISPLAY not set (GUI unavailable)")
        else:
            socket_dir = Path("/tmp/.X11-unix")
            if socket_dir.exists():
                add("ok", f"DISPLAY={display}")
            else:
                add("warn", "DISPLAY is set but /tmp/.X11-unix is missing")

    _check_web_deps(add)

    return items


@dataclass
class CleanupReport:
    resu_removed: int = 0
    logs_truncated: int = 0
    bytes_freed: int = 0
    cid_removed: int = 0
    pycache_removed: int = 0
    skipped_active: list[str] = field(default_factory=list)


def _truncate_file(path: Path, max_bytes: int) -> int:
    size = path.stat().st_size
    if size <= max_bytes:
        return 0
    with path.open("rb") as handle:
        handle.seek(max(0, size - max_bytes))
        tail = handle.read()
    with path.open("wb") as handle:
        handle.write(tail)
    return size - len(tail)


def _safe_case_dir(runs_dir: Path, case_id: str) -> Path | None:
    if not case_id:
        return None
    case_str = str(case_id).strip()
    if not case_str:
        return None
    if "\\" in case_str:
        return None
    parts = Path(case_str).parts
    if len(parts) != 1 or parts[0] in {".", ".."}:
        return None
    candidate = (runs_dir / case_str).resolve()
    if not is_within_root(candidate, runs_dir.resolve()):
        return None
    return candidate


def _case_dirs(runs_dir: Path) -> Iterable[Path]:
    root = runs_dir.resolve()
    return [p for p in campaign_case_dirs(runs_dir) if is_within_root(p, root)]


def _iter_case_dirs(runs_dir: Path, cases: Sequence[str] | None) -> Iterable[Path]:
    if not cases:
        return _case_dirs(runs_dir)
    selected: list[Path] = []
    for case_id in cases:
        case_dir = _safe_case_dir(runs_dir, str(case_id))
        if case_dir and case_dir.is_dir():
            selected.append(case_dir)
    return selected


def _normalize_resu_names(values: Sequence[str] | None) -> set[str]:
    if not values:
        return set()
    normalized: set[str] = set()
    for raw in values:
        name = str(raw).strip()
        if not name:
            continue
        if "/" in name or "\\" in name:
            continue
        if name in {".", ".."}:
            continue
        normalized.add(name)
    return normalized


def cleanup_runs(
    runs_dir: Path,
    prune_resu: bool = False,
    keep_last: int = 1,
    keep_resu: Sequence[str] | None = None,
    delete_resu: Sequence[str] | None = None,
    max_log_mb: float = 0.0,
    clear_cid: bool = False,
    clear_pyc: bool = False,
    dry_run: bool = False,
    cases: Sequence[str] | None = None,
    adapter=None,
) -> CleanupReport:
    report = CleanupReport()
    if not runs_dir.is_dir():
        return report
    adapter = adapter or _default_adapter()
    keep_last = max(0, keep_last)
    max_bytes = int(max_log_mb * 1024 * 1024) if max_log_mb > 0 else 0
    keep_names = _normalize_resu_names(keep_resu)
    delete_names = _normalize_resu_names(delete_resu)
    if keep_names and delete_names:
        raise ValueError("keep_resu and delete_resu are mutually exclusive")
    log_names = adapter.cleanup_log_names
    statuses = {case_id: str(record.get("status") or "") for case_id, record in load_registry(runs_dir).items()}

    for case_dir in _iter_case_dirs(runs_dir, cases):
        if statuses.get(case_dir.name) in (STATUS_RUNNING, STATUS_PENDING):
            # Never delete or truncate files a live run is writing.
            report.skipped_active.append(case_dir.name)
            continue
        # Only the folders the adapter reports as runs are ever deleted.
        resu_dirs = adapter.list_run_dirs(case_dir)
        if prune_resu:
            if keep_names:
                # A case that has none of the kept folders keeps everything: the
                # names were picked from another case's runs, or mistyped.
                kept = [resu_dir for resu_dir in resu_dirs if resu_dir.name in keep_names]
                targets = [resu_dir for resu_dir in resu_dirs if resu_dir.name not in keep_names] if kept else []
            elif delete_names:
                targets = [resu_dir for resu_dir in resu_dirs if resu_dir.name in delete_names]
            else:
                targets = resu_dirs[keep_last:]
            for old_dir in targets:
                if dry_run:
                    report.resu_removed += 1
                    continue
                if old_dir.is_symlink():
                    # Unlink the symlink only; never follow it into the target directory.
                    with contextlib.suppress(OSError):
                        old_dir.unlink()
                else:
                    shutil.rmtree(old_dir, ignore_errors=True)
                report.resu_removed += 1

        if clear_cid:
            cid_path = case_dir / ".csauto.cid"
            if cid_path.exists():
                if dry_run:
                    report.cid_removed += 1
                else:
                    try:
                        cid_path.unlink()
                        report.cid_removed += 1
                    except OSError:
                        pass

        if max_bytes > 0:
            candidates: list[Path] = []
            for name in log_names:
                candidate = case_dir / name
                if candidate.is_file():
                    candidates.append(candidate)
            for resu_dir in resu_dirs:
                if not resu_dir.is_dir():
                    continue
                for name in log_names:
                    candidate = resu_dir / name
                    if candidate.is_file():
                        candidates.append(candidate)
            for path in candidates:
                if path.stat().st_size <= max_bytes:
                    continue
                if dry_run:
                    report.logs_truncated += 1
                    report.bytes_freed += max(0, path.stat().st_size - max_bytes)
                    continue
                freed = _truncate_file(path, max_bytes)
                if freed > 0:
                    report.logs_truncated += 1
                    report.bytes_freed += freed

        if clear_pyc:
            for pycache in case_dir.rglob("__pycache__"):
                if not pycache.is_dir():
                    continue
                if dry_run:
                    report.pycache_removed += 1
                    continue
                shutil.rmtree(pycache, ignore_errors=True)
                report.pycache_removed += 1

    return report


__all__ = ["CleanupReport", "DoctorItem", "cleanup_runs", "run_doctor"]
