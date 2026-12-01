import contextlib
import inspect
import math
import os
import shlex
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ..control import control_case
from ..execution import resolve_runtime
from ..logs import find_case_file
from ..maintenance import cleanup_runs
from ..platform import GUI_NEEDS_X_DISPLAY, spawn_detached
from ..registry import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PREPARED,
    STATUS_RUNNING,
    campaign_case_dirs,
    registry_transaction,
    update_case,
    write_campaign_settings,
)
from ..runner import resolve_case_resources, run_cases
from ..web_support import default_web_max_parallel, kill_case, log_case_action, normalize_convergence
from .common import shared_models


def gui_command(adapter: Any, case_dir: Any, selection: Any, gui_env: dict[str, str]) -> list[str]:
    """The adapter's GUI command, with the display settings when its override accepts them.

    Adapters written before `gui_env` existed override `build_gui_command`
    without it; they still open, at the default scaling.
    """
    build = adapter.build_gui_command
    params = inspect.signature(build).parameters.values()
    if any(p.name == "gui_env" or p.kind is p.VAR_KEYWORD for p in params):
        return build(case_dir, selection, gui_env=gui_env)
    return build(case_dir, selection)


def register_action_routes(app: Any, ctx: Any, components: dict[str, Any]) -> None:
    BaseModel = components["BaseModel"]
    Header = components["Header"]

    models = shared_models()
    CleanupResponse = models["CleanupResponse"]
    SuccessResponse = models["SuccessResponse"]
    Request = components["Request"]

    class CaseFileUpdatePayload(BaseModel):
        case: str | None = None
        kind: str | None = None
        content: str | None = None

    class CaseNotePayload(BaseModel):
        case: str | None = None
        note: str | None = None

    class CaseConvergencePayload(BaseModel):
        case: str | None = None
        convergence: str | None = None

    class CleanupCasesPayload(BaseModel):
        cases: list[str] | str | None = None
        keep_last: int = 1
        max_log_mb: float = 50.0
        keep_resu: list[str] | str | None = None
        delete_resu: list[str] | str | None = None
        prune_resu: bool = True
        clear_cid: bool = True
        clear_pyc: bool = False
        dry_run: bool = False

    class KillCasesPayload(BaseModel):
        cases: list[str] | str | None = None

    class ControlCasePayload(BaseModel):
        cases: list[str] | str | None = None
        action: str | None = None
        value: float | None = None

    class OpenGuiPayload(BaseModel):
        case: str | None = None
        scale: float | None = None

    class RunCasePayload(BaseModel):
        cases: list[str] | str | None = None
        n: int | None = None
        nt: int | None = None
        max_parallel: int | None = None
        restart: bool = False
        restart_mode: str = ""
        restart_value: float | None = None
        restart_path: str | None = None

    def normalize_cases(raw: list[str] | str | None) -> list[str] | None:
        if isinstance(raw, str):
            return [raw]
        return raw

    def _option_value(option: Any, raw: float | None, http_exc: type) -> int | float | None:
        """Check `raw` against a ControlAction or RestartMode: required, positive, and of its kind."""
        if not option.value_label:
            if raw is not None:
                raise http_exc(status_code=400, detail=f"{option.name} takes no value")
            return None
        if raw is None or not math.isfinite(float(raw)) or raw <= 0:
            raise http_exc(status_code=400, detail=f"{option.name} needs a positive value ({option.value_label})")
        if option.value_kind == "int":
            if not float(raw).is_integer():
                raise http_exc(status_code=400, detail=f"{option.name} needs a whole number ({option.value_label})")
            return int(raw)
        return float(raw)

    def _parse_restart_params(
        payload: RunCasePayload,
        http_exc: type,
    ) -> tuple[bool, str | None, int | float | None, str | None]:
        restart_mode_raw = (payload.restart_mode or "").strip()
        restart_path = (payload.restart_path or "").strip() or None
        restart = bool(payload.restart or restart_mode_raw or payload.restart_value is not None or restart_path)
        if not restart:
            return False, None, None, None
        if not restart_mode_raw:
            if payload.restart_value is not None:
                raise http_exc(status_code=400, detail="restart_value needs a restart_mode")
            return True, None, None, restart_path
        mode = ctx.adapter.restart_mode(restart_mode_raw)
        if mode is None:
            names = ", ".join(m.name for m in ctx.adapter.restart_modes) or "none"
            raise http_exc(status_code=400, detail=f"Unknown restart_mode {restart_mode_raw!r} (expected: {names})")
        return True, mode.name, _option_value(mode, payload.restart_value, http_exc), restart_path

    @app.post("/api/case_file", response_model=SuccessResponse)
    def api_case_file_update(
        request: Request,
        payload: CaseFileUpdatePayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        if not payload.kind or payload.content is None:
            raise ctx.http_exception_cls(status_code=400, detail="Missing case, kind, content parameters")
        case_id, case_dir = ctx.validated_case_dir(payload.case)
        target = find_case_file(case_dir, payload.kind, ctx.adapter)
        if not target:
            raise ctx.http_exception_cls(status_code=404, detail=f"File {payload.kind} not found for {case_id}")
        try:
            target.write_text(payload.content, encoding="utf-8")
        except OSError as exc:
            raise ctx.http_exception_cls(status_code=500, detail=f"Write failed: {exc}") from exc
        log_case_action(
            ctx.runs_dir,
            case_id,
            "save_file",
            {"kind": payload.kind, "bytes": len(payload.content)},
            actor=request.client.host if request.client else None,
        )
        return {"status": "ok"}

    @app.post("/api/case_note", response_model=SuccessResponse)
    def api_case_note(
        request: Request,
        payload: CaseNotePayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        if payload.note is None:
            raise ctx.http_exception_cls(status_code=400, detail="Missing case, note parameters")
        case_id, _case_dir = ctx.validated_case_dir(payload.case)
        note = payload.note.strip()
        if "\n" in note or "\r" in note:
            note = " ".join(note.splitlines()).strip()
        with registry_transaction(ctx.runs_dir) as registry:
            update_case(registry, case_id, note=note)
        ctx.invalidate_status_cache()
        log_case_action(
            ctx.runs_dir, case_id, "note", {"note": note}, actor=request.client.host if request.client else None
        )
        return {"status": "ok"}

    @app.post("/api/case_convergence", response_model=SuccessResponse)
    def api_case_convergence(
        request: Request,
        payload: CaseConvergencePayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        if payload.convergence is None:
            raise ctx.http_exception_cls(status_code=400, detail="Missing case, convergence parameters")
        case_id, _case_dir = ctx.validated_case_dir(payload.case)
        convergence = normalize_convergence(payload.convergence)
        if convergence is None:
            raise ctx.http_exception_cls(
                status_code=400, detail="convergence must be converged, not_converged, or empty"
            )
        with registry_transaction(ctx.runs_dir) as registry:
            record = registry.get(case_id)
            if record is None:
                raise ctx.http_exception_cls(status_code=404, detail=f"Case not found: {case_id}")
            status = str(record.get("status") or "").upper()
            if status not in {STATUS_DONE, STATUS_FAILED}:
                raise ctx.http_exception_cls(status_code=400, detail="Convergence can only be set for finished cases")
            update_case(registry, case_id, convergence=convergence)
        ctx.invalidate_status_cache()
        log_case_action(
            ctx.runs_dir,
            case_id,
            "convergence",
            {"value": convergence},
            actor=request.client.host if request.client else None,
        )
        return {"status": "ok"}

    @app.post("/api/cleanup_cases", response_model=CleanupResponse)
    def api_cleanup_cases(
        request: Request,
        payload: CleanupCasesPayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        ctx.require_auth(x_csauto_token, authorization)
        cases = normalize_cases(payload.cases)
        if not cases:
            raise ctx.http_exception_cls(status_code=400, detail="Missing cases parameter")
        try:
            case_ids = [ctx.validate_case(case) for case in cases]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        keep_resu = ctx.parse_resu_dir_list(payload.keep_resu, "keep_resu")
        delete_resu = ctx.parse_resu_dir_list(payload.delete_resu, "delete_resu")
        if keep_resu and delete_resu:
            raise ctx.http_exception_cls(status_code=400, detail="keep_resu and delete_resu are mutually exclusive")

        had_runs = {case_id for case_id in case_ids if ctx.adapter.list_run_dirs(ctx.runs_dir / case_id)}
        report = cleanup_runs(
            ctx.runs_dir,
            prune_resu=bool(payload.prune_resu),
            keep_last=max(0, payload.keep_last),
            keep_resu=keep_resu,
            delete_resu=delete_resu,
            max_log_mb=max(0.0, payload.max_log_mb),
            clear_cid=bool(payload.clear_cid),
            clear_pyc=bool(payload.clear_pyc),
            dry_run=bool(payload.dry_run),
            cases=case_ids,
            adapter=ctx.adapter,
        )
        actor = request.client.host if request.client else None
        # A finished case whose runs were all deleted goes back to PREPARED.
        if payload.prune_resu and not payload.dry_run:
            with registry_transaction(ctx.runs_dir) as registry:
                for case_id in had_runs:
                    if ctx.adapter.list_run_dirs(ctx.runs_dir / case_id):
                        continue
                    current = registry.get(case_id, {}).get("status", "")
                    if current in (STATUS_DONE, STATUS_FAILED):
                        # Without a start time, a refresh no longer reads the verdict of the
                        # deleted run from logs that live outside the run folders.
                        update_case(
                            registry,
                            case_id,
                            status=STATUS_PREPARED,
                            convergence=None,
                            start_time=None,
                            end_time=None,
                        )
        for case_id in case_ids:
            log_case_action(
                ctx.runs_dir,
                case_id,
                "cleanup",
                {
                    "prune_resu": bool(payload.prune_resu),
                    "keep_last": payload.keep_last,
                    "keep_resu": keep_resu,
                    "delete_resu": delete_resu,
                    "max_log_mb": payload.max_log_mb,
                    "clear_cid": bool(payload.clear_cid),
                    "clear_pyc": bool(payload.clear_pyc),
                    "dry_run": bool(payload.dry_run),
                    "resu_removed": report.resu_removed,
                    "logs_truncated": report.logs_truncated,
                    "bytes_freed": report.bytes_freed,
                },
                actor=actor,
            )
        ctx.invalidate_status_cache()
        return {
            "resu_removed": report.resu_removed,
            "logs_truncated": report.logs_truncated,
            "bytes_freed": report.bytes_freed,
            "cid_removed": report.cid_removed,
            "pycache_removed": report.pycache_removed,
            "skipped_active": report.skipped_active,
        }

    @app.post("/api/kill_case", response_model=SuccessResponse)
    def api_kill_case(
        request: Request,
        payload: KillCasesPayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        cases = normalize_cases(payload.cases)
        if not cases:
            raise ctx.http_exception_cls(status_code=400, detail="Missing cases parameter")
        try:
            case_ids = [ctx.validate_case(case) for case in cases]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        actor = request.client.host if request.client else None
        errors: list[str] = []
        if len(case_ids) == 1:
            try:
                kill_case(
                    ctx.runs_dir, case_ids[0], actor=actor, job_id_patterns=ctx.job_id_patterns, adapter=ctx.adapter
                )
            except Exception as exc:
                errors.append(f"{case_ids[0]}: {exc}")
        else:
            workers = max(1, min(len(case_ids), (os.cpu_count() or 2), 8))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(
                        kill_case,
                        ctx.runs_dir,
                        case_id,
                        actor=actor,
                        job_id_patterns=ctx.job_id_patterns,
                        adapter=ctx.adapter,
                    ): case_id
                    for case_id in case_ids
                }
                for future in as_completed(futures):
                    case_id = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        errors.append(f"{case_id}: {exc}")
        if errors:
            raise ctx.http_exception_cls(status_code=500, detail="; ".join(errors))
        ctx.invalidate_status_cache()
        return {"status": "ok"}

    @app.post("/api/control_case", response_model=SuccessResponse)
    def api_control_case(
        request: Request,
        payload: ControlCasePayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        ctx.require_capability("control")
        action = ctx.adapter.control_action(payload.action or "")
        if action is None:
            names = ", ".join(a.name for a in ctx.adapter.control_actions)
            raise ctx.http_exception_cls(status_code=400, detail=f"Invalid action (expected one of: {names})")
        value = _option_value(action, payload.value, ctx.http_exception_cls)
        cases = normalize_cases(payload.cases)
        if not cases:
            raise ctx.http_exception_cls(status_code=400, detail="Missing cases parameter")
        try:
            case_ids = [ctx.validate_case(case) for case in cases]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        actor = request.client.host if request.client else None
        errors: list[str] = []
        if len(case_ids) == 1:
            try:
                control_case(
                    ctx.runs_dir,
                    case_ids[0],
                    action.name,
                    value=value,
                    source="web",
                    actor=actor,
                    adapter=ctx.adapter,
                )
            except Exception as exc:
                errors.append(f"{case_ids[0]}: {exc}")
        else:
            workers = max(1, min(len(case_ids), (os.cpu_count() or 2), 8))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(
                        control_case,
                        ctx.runs_dir,
                        case_id,
                        action.name,
                        value=value,
                        source="web",
                        actor=actor,
                        adapter=ctx.adapter,
                    ): case_id
                    for case_id in case_ids
                }
                for future in as_completed(futures):
                    case_id = futures[future]
                    try:
                        future.result()
                    except Exception as exc:
                        errors.append(f"{case_id}: {exc}")
        if errors:
            raise ctx.http_exception_cls(status_code=500, detail="; ".join(errors))
        ctx.invalidate_status_cache()
        return {"status": "ok"}

    @app.post("/api/open_gui", response_model=SuccessResponse)
    def api_open_gui(
        request: Request,
        payload: OpenGuiPayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        ctx.require_capability("gui")
        case_id, case_dir = ctx.validated_case_dir(payload.case)
        if GUI_NEEDS_X_DISPLAY and not os.environ.get("DISPLAY"):
            raise ctx.http_exception_cls(status_code=500, detail="DISPLAY not set on server")
        try:
            runtime_selection = resolve_runtime(
                runtime=ctx.runtime,
                docker_image=ctx.docker_image,
                solver_bin=ctx.solver_bin,
                singularity_image=ctx.singularity_image,
                singularity_bin=ctx.singularity_bin,
                adapter=ctx.adapter,
            )
        except Exception as exc:
            raise ctx.http_exception_cls(status_code=500, detail=f"Runtime error: {exc}") from exc
        # The client reports its devicePixelRatio so the GUI matches the
        # user's display scaling (WSLg/X11 default to 96dpi otherwise). A GUI
        # without X scales itself to its screen: a factor would scale it twice.
        gui_env: dict[str, str] = {}
        if GUI_NEEDS_X_DISPLAY and payload.scale is not None and 1.0 < payload.scale <= 4.0:
            gui_env["QT_SCALE_FACTOR"] = f"{payload.scale:.2f}"
        try:
            cmd = gui_command(ctx.adapter, case_dir, runtime_selection, gui_env)
        except FileNotFoundError as exc:
            raise ctx.http_exception_cls(status_code=404, detail="Solver setup file not found for case") from exc
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        cmd_str = " ".join(shlex.quote(part) for part in cmd)
        gui_log = case_dir / ".csauto.gui.log"
        try:
            with gui_log.open("wb") as log_handle:
                proc = spawn_detached(
                    cmd,
                    cwd=case_dir,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, **gui_env},
                )
        except Exception as exc:
            raise ctx.http_exception_cls(status_code=500, detail=f"Launch error: {exc}") from exc
        # A GUI that dies immediately (missing X socket, broken image, ...)
        # would otherwise fail silently: catch the early exit and surface it.
        try:
            returncode = proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            returncode = None
        if returncode is not None and returncode != 0:
            tail = ""
            with contextlib.suppress(OSError):
                tail = gui_log.read_text(encoding="utf-8", errors="ignore").strip()[-500:]
            raise ctx.http_exception_cls(
                status_code=500,
                detail=f"GUI exited immediately (code {returncode}): {tail or 'no output'}",
            )
        log_case_action(
            ctx.runs_dir,
            case_id,
            "open_gui",
            {"command": cmd_str},
            actor=request.client.host if request.client else None,
        )
        return {"status": "ok"}

    @app.post("/api/case_options", response_model=None)
    def api_set_case_options(
        payload: dict[str, Any],
        request: Request,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Save case options ({"options": {key: value}}, "" for automatic) for the campaign, in RUNS/campaign.json.

        csauto keeps them itself: no file of the cases or of the template changes.
        """
        ctx.require_auth(x_csauto_token, authorization)
        options = payload.get("options")
        if not isinstance(options, dict) or not all(isinstance(v, str) for v in options.values()):
            raise ctx.http_exception_cls(status_code=400, detail="Expected {'options': {key: value}}.")
        try:
            chosen = ctx.adapter.check_case_options(options)
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        settings = write_campaign_settings(ctx.runs_dir, chosen)
        actor = request.client.host if request.client else None
        for case_dir in campaign_case_dirs(ctx.runs_dir):
            log_case_action(ctx.runs_dir, case_dir.name, "case_options", {"options": chosen}, actor=actor)
        return {"settings": settings}

    @app.post("/api/setup_warnings", response_model=None)
    def api_setup_warnings(
        payload: KillCasesPayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        """Problems in the input files of the given cases, to show before running them."""
        ctx.require_auth(x_csauto_token, authorization)
        try:
            case_ids = [ctx.validate_case(case) for case in normalize_cases(payload.cases)]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        warnings: list[str] = []
        for case_id in case_ids:
            with contextlib.suppress(OSError, ValueError):  # FileNotFoundError is an OSError
                setup_file = ctx.adapter.find_setup_file(ctx.runs_dir / case_id)
                # Only what stops the run: the warnings are already shown above the dashboard's panels.
                notes = [note.text for note in ctx.adapter.setup_notes(setup_file) if note.level == "error"]
                warnings += [w for w in [*notes, *ctx.adapter.setup_warnings(setup_file)] if w not in warnings]
        return {"warnings": warnings}

    @app.post("/api/run_case", response_model=SuccessResponse)
    def api_run_case(
        payload: RunCasePayload,
        x_csauto_token: str | None = Header(default=None),
        authorization: str | None = Header(default=None),
    ) -> dict[str, str]:
        ctx.require_auth(x_csauto_token, authorization)
        cases = normalize_cases(payload.cases)
        if not cases:
            raise ctx.http_exception_cls(status_code=400, detail="Missing cases parameter")
        try:
            case_ids = [ctx.validate_case(case) for case in cases]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc

        if (payload.n is not None and payload.n <= 0) or (payload.nt is not None and payload.nt <= 0):
            raise ctx.http_exception_cls(status_code=400, detail="n, nt, and max_parallel must be integers > 0")
        # n and nt may come from each case's DOE row (csauto_mpi, csauto_omp); every case must end up with both.
        try:
            resolved = [resolve_case_resources(ctx.runs_dir / case_id, payload.n, payload.nt) for case_id in case_ids]
        except ValueError as exc:
            raise ctx.http_exception_cls(status_code=400, detail=str(exc)) from exc
        if payload.max_parallel is None:
            cores_per_case = max(n * nt for n, nt in resolved)
            max_parallel = default_web_max_parallel(
                len(case_ids), ctx.runs_dir, STATUS_RUNNING, cores_per_case, ctx.use_slurm
            )
        elif payload.max_parallel <= 0:
            raise ctx.http_exception_cls(status_code=400, detail="n, nt, and max_parallel must be integers > 0")
        else:
            max_parallel = payload.max_parallel

        restart, restart_mode, restart_value, restart_path = _parse_restart_params(
            payload,
            ctx.http_exception_cls,
        )
        if restart:
            ctx.require_capability("restart")

        try:
            runtime_selection = resolve_runtime(
                runtime=ctx.runtime,
                docker_image=ctx.docker_image,
                solver_bin=ctx.solver_bin,
                singularity_image=ctx.singularity_image,
                singularity_bin=ctx.singularity_bin,
                adapter=ctx.adapter,
            )
        except Exception as exc:
            raise ctx.http_exception_cls(status_code=500, detail=f"Launch error: {exc}") from exc

        try:
            run_cases(
                ctx.runs_dir,
                payload.n,
                payload.nt,
                max_parallel=max_parallel,
                case_filter=case_ids,
                docker_image=runtime_selection.docker_image,
                runtime=runtime_selection.runtime,
                solver_bin=runtime_selection.solver_bin,
                singularity_image=runtime_selection.singularity_image,
                singularity_bin=runtime_selection.singularity_bin,
                resume_only_failed=False,
                restart=restart,
                restart_mode=restart_mode,
                restart_value=restart_value,
                restart_path=restart_path,
                use_slurm=ctx.use_slurm,
                mpi_exec_options=ctx.mpi_exec_options,
                source="web",
                adapter=ctx.adapter,
            )
        except ctx.http_exception_cls:
            raise
        except Exception as exc:
            raise ctx.http_exception_cls(status_code=500, detail=f"Launch error: {exc}") from exc
        ctx.invalidate_status_cache()
        return {"status": "ok"}
