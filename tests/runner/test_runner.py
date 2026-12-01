from __future__ import annotations

import subprocess
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from csauto.platform import IS_WINDOWS, terminate_tree
from csauto.registry import (
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_PREPARED,
    STATUS_RUNNING,
    load_registry,
    registry_transaction,
    save_registry,
    update_case,
)
from csauto.runner import (
    refresh_status,
    run_cases,
)
from csauto.solvers.code_saturne import CodeSaturneAdapter

CS_ADAPTER = CodeSaturneAdapter()


def test_run_cases_updates_registry(monkeypatch, runs_dir: Path, case_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")

    monkeypatch.setattr("csauto.runner.read_container_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    class DummyProc:
        def __init__(self, pid: int = 12345) -> None:
            self.pid = pid

    monkeypatch.setattr("subprocess.Popen", lambda *_args, **_kwargs: DummyProc())

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=2,
        case_filter=["case0001"],
        docker_image="image",
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    record = registry["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert record["pid"] == 12345
    assert record["start_time"]
    assert (case_dir / ".csauto.history.jsonl").is_file()


@pytest.mark.symlink
def test_run_cases_docker_rejects_broken_mesh_symlink(monkeypatch, runs_dir: Path, case_factory) -> None:
    case_factory(runs_dir, "case0001")
    (runs_dir / "MESH").symlink_to(runs_dir.parent / "gone", target_is_directory=True)

    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    with pytest.raises(RuntimeError, match="does not exist"):
        run_cases(
            runs_dir,
            nprocs=2,
            nt=1,
            max_parallel=1,
            case_filter=["case0001"],
            docker_image="image",
            resume_only_failed=False,
            source="test",
        )


def test_run_cases_native_runtime_updates_registry(monkeypatch, runs_dir: Path, case_factory, fake_program) -> None:
    case_factory(runs_dir, "case0001")
    solver_bin = fake_program(runs_dir / "code_saturne")

    class DummyProc:
        def __init__(self, pid: int = 23456) -> None:
            self.pid = pid

    popen_calls: list[list[str]] = []

    def popen_stub(args, *_fargs, **_kwargs):
        popen_calls.append(list(args))
        return DummyProc()

    monkeypatch.setattr("subprocess.Popen", popen_stub)

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=1,
        case_filter=["case0001"],
        runtime="native",
        solver_bin=str(solver_bin),
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    record = registry["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert record["pid"] == 23456
    assert record["runtime"] == "native"
    assert popen_calls
    # The command runs behind csauto's wrapper, which records its exit status.
    assert popen_calls[0][:2] == [sys.executable, "-I"]
    assert Path(popen_calls[0][2]).name == "_exitwrap.py"
    assert popen_calls[0][3:6] == [".csauto.exitcode", str(solver_bin.resolve()), "run"]


def test_run_cases_restart_adds_restart_args(monkeypatch, runs_dir: Path, case_factory, fake_program) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    checkpoint_dir = case_dir / "RESU" / "001" / "checkpoint"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    (checkpoint_dir / "main.csc").write_text("dummy", encoding="utf-8")
    (case_dir / "RESU" / "001" / "run_solver.log").write_text(
        "Checkpoint at iteration 500, physical time         5.00000\n",
        encoding="utf-8",
    )
    solver_bin = fake_program(runs_dir / "code_saturne")

    class DummyProc:
        def __init__(self, pid: int = 34567) -> None:
            self.pid = pid

    popen_calls: list[list[str]] = []

    def popen_stub(args, *_fargs, **_kwargs):
        popen_calls.append([str(part) for part in args])
        return DummyProc()

    monkeypatch.setattr("subprocess.Popen", popen_stub)

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=1,
        case_filter=["case0001"],
        runtime="native",
        solver_bin=str(solver_bin),
        restart=True,
        restart_mode="iterations",
        restart_value=250,
        resume_only_failed=False,
        source="test",
    )

    assert popen_calls
    param_arg = next((arg for arg in popen_calls[0] if arg.startswith("--parametric-args=")), "")
    assert param_arg
    assert "--restart=001" in param_arg
    assert "--iter-num=750" in param_arg
    assert ";" not in param_arg


def test_run_cases_slurm_scheduler_submits_job(monkeypatch, runs_dir: Path, case_factory, fake_program) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    solver_bin = fake_program(runs_dir / "code_saturne")
    mpi_opts = "--mca btl vader,self,tcp --bind-to core"

    monkeypatch.setenv("CSAUTO_USE_SLURM", "1")
    monkeypatch.setattr(
        "shutil.which",
        lambda name: "/usr/bin/sbatch" if name == "sbatch" else ("/usr/bin/squeue" if name == "squeue" else None),
    )

    submit_calls: list[list[str]] = []

    def run_stub(args, *_fargs, **_kwargs):
        submit_calls.append([str(part) for part in args])
        return subprocess.CompletedProcess(args, 0, stdout="12345;cluster\n", stderr="")

    def popen_fail(*_args, **_kwargs):
        raise AssertionError("Popen should not be used for Slurm submission")

    monkeypatch.setattr("subprocess.run", run_stub)
    monkeypatch.setattr("subprocess.Popen", popen_fail)

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=1,
        case_filter=["case0001"],
        runtime="native",
        solver_bin=str(solver_bin),
        mpi_exec_options=mpi_opts,
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    record = registry["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert record["pid"] is None
    assert record["job_id"] == "12345"
    assert record["scheduler"] == "slurm"
    assert (case_dir / ".csauto.jobid").read_text(encoding="utf-8").strip() == "12345"
    assert submit_calls
    assert submit_calls[0][0] == "sbatch"
    assert "--parsable" in submit_calls[0]
    assert "--wrap" in submit_calls[0]
    wrap_value = submit_calls[0][submit_calls[0].index("--wrap") + 1]
    assert "CS_MPIEXEC_OPTIONS=" in wrap_value
    assert "--bind-to core" in wrap_value
    # The job ends with the solver's status, so Slurm sees failures too.
    assert wrap_value.endswith("; rc=$?; echo $rc > .csauto.exitcode; exit $rc")


def test_run_cases_docker_runtime_can_submit_via_slurm(monkeypatch, runs_dir: Path, case_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")

    monkeypatch.setattr(
        "shutil.which",
        lambda name: (
            "/usr/bin/docker"
            if name == "docker"
            else ("/usr/bin/sbatch" if name == "sbatch" else ("/usr/bin/squeue" if name == "squeue" else None))
        ),
    )

    submit_calls: list[list[str]] = []

    def run_stub(args, *_fargs, **_kwargs):
        submit_calls.append([str(part) for part in args])
        return subprocess.CompletedProcess(args, 0, stdout="45678;cluster\n", stderr="")

    def popen_fail(*_args, **_kwargs):
        raise AssertionError("Popen should not be used for Slurm submission")

    monkeypatch.setattr("subprocess.run", run_stub)
    monkeypatch.setattr("subprocess.Popen", popen_fail)

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=1,
        case_filter=["case0001"],
        runtime="docker",
        docker_image="dummy/image:latest",
        use_slurm=True,
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    record = registry["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert record["pid"] is None
    assert record["job_id"] == "45678"
    assert record["scheduler"] == "slurm"
    assert record["runtime"] == "docker"
    assert record["cidfile"] == str(case_dir / ".csauto.cid")
    assert (case_dir / ".csauto.jobid").read_text(encoding="utf-8").strip() == "45678"
    assert submit_calls
    assert submit_calls[0][0] == "sbatch"
    wrap_value = submit_calls[0][submit_calls[0].index("--wrap") + 1]
    assert "docker run" in wrap_value
    assert "--cidfile" in wrap_value
    assert "dummy/image:latest" in wrap_value


def test_run_cases_singularity_runtime_can_submit_via_slurm_with_cleanenv(
    monkeypatch, runs_dir: Path, case_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    sif_path = runs_dir / "code_saturne.sif"
    sif_path.write_text("dummy", encoding="utf-8")
    mpi_opts = "--mca btl self,vader --bind-to none"

    monkeypatch.setattr(
        "shutil.which",
        lambda name: (
            "/usr/bin/apptainer"
            if name == "apptainer"
            else ("/usr/bin/sbatch" if name == "sbatch" else ("/usr/bin/squeue" if name == "squeue" else None))
        ),
    )

    submit_calls: list[list[str]] = []

    def run_stub(args, *_fargs, **_kwargs):
        submit_calls.append([str(part) for part in args])
        return subprocess.CompletedProcess(args, 0, stdout="56789;cluster\n", stderr="")

    def popen_fail(*_args, **_kwargs):
        raise AssertionError("Popen should not be used for Slurm submission")

    monkeypatch.setattr("subprocess.run", run_stub)
    monkeypatch.setattr("subprocess.Popen", popen_fail)

    run_cases(
        runs_dir,
        nprocs=2,
        nt=1,
        max_parallel=1,
        case_filter=["case0001"],
        runtime="singularity",
        singularity_image=str(sif_path),
        singularity_bin="apptainer",
        use_slurm=True,
        mpi_exec_options=mpi_opts,
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    record = registry["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert record["pid"] is None
    assert record["job_id"] == "56789"
    assert record["scheduler"] == "slurm"
    assert record["runtime"] == "singularity"
    assert submit_calls
    assert submit_calls[0][0] == "sbatch"
    assert "--wrap" not in submit_calls[0]
    assert "--ntasks" in submit_calls[0]
    assert submit_calls[0][submit_calls[0].index("--ntasks") + 1] == "2"
    assert "--cpus-per-task" in submit_calls[0]
    assert submit_calls[0][submit_calls[0].index("--cpus-per-task") + 1] == "1"
    script_path = Path(submit_calls[0][-1])
    assert script_path == case_dir / ".csauto.slurm.sh"
    script_text = script_path.read_text(encoding="utf-8")
    assert "=== Step 1/3: Case preparation ===" in script_text
    assert "=== Step 2/3: Solver execution ===" in script_text
    assert "=== Step 3/3: Finalization ===" in script_text
    assert "apptainer" in script_text
    assert "--cleanenv" in script_text
    assert "CS_MPIEXEC_OPTIONS=--mca btl self,vader --bind-to none" in script_text
    assert "--env OMP_NUM_THREADS=1" in script_text
    assert "srun --ntasks=2 --cpus-per-task=1" in script_text
    assert "exec ./cs_solver --mpi" in script_text
    assert str(sif_path.resolve()) in script_text


def test_run_cases_respects_max_parallel_with_slurm_jobs(
    monkeypatch, runs_dir: Path, case_factory, fake_program
) -> None:
    case1 = case_factory(runs_dir, "case0001")
    case_factory(runs_dir, "case0002")
    solver_bin = fake_program(runs_dir / "code_saturne")

    with registry_transaction(runs_dir) as registry:
        update_case(
            registry,
            "case0001",
            path=str(case1),
            status=STATUS_RUNNING,
            pid=None,
            job_id="12345",
            start_time=(datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds"),
        )

    class StopSleep(Exception):
        pass

    def sleep_stub(_seconds: float) -> None:
        raise StopSleep()

    monkeypatch.setenv("CSAUTO_USE_SLURM", "0")
    monkeypatch.setattr("csauto.runner._is_slurm_job_active", lambda _job_id: True)
    monkeypatch.setattr("csauto.runner.time.sleep", sleep_stub)

    with pytest.raises(StopSleep):
        run_cases(
            runs_dir,
            nprocs=2,
            nt=1,
            max_parallel=1,
            case_filter=["case0002"],
            runtime="native",
            solver_bin=str(solver_bin),
            resume_only_failed=False,
            source="test",
        )


def test_run_cases_serializes_concurrent_launchers(
    monkeypatch,
    runs_dir: Path,
    case_factory,
    fake_program,
) -> None:
    case_factory(runs_dir, "case0001")
    case_factory(runs_dir, "case0002")
    solver_bin = fake_program(runs_dir / "code_saturne")

    class DummyProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    class StopSleep(Exception):
        pass

    first_restart_ready = threading.Event()
    release_first_restart = threading.Event()
    popen_calls: list[list[str]] = []
    errors: list[BaseException] = []
    restart_calls = {"count": 0}

    def restart_stub(*_args, **_kwargs):
        restart_calls["count"] += 1
        if restart_calls["count"] == 1:
            first_restart_ready.set()
            assert release_first_restart.wait(timeout=2)
        return [], {}

    def popen_stub(args, *_fargs, **_kwargs):
        popen_calls.append([str(part) for part in args])
        return DummyProc(10000 + len(popen_calls))

    def sleep_stub(_seconds: float) -> None:
        raise StopSleep()

    def run_target(case_id: str) -> None:
        try:
            run_cases(
                runs_dir,
                nprocs=2,
                nt=1,
                max_parallel=1,
                case_filter=[case_id],
                runtime="native",
                solver_bin=str(solver_bin),
                restart=True,
                resume_only_failed=False,
                source="test",
            )
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr("csauto.solvers.code_saturne.CodeSaturneAdapter.build_restart_args", restart_stub)
    monkeypatch.setattr("subprocess.Popen", popen_stub)
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: True)
    monkeypatch.setattr("csauto.runner.time.sleep", sleep_stub)

    first = threading.Thread(target=run_target, args=("case0001",))
    second = threading.Thread(target=run_target, args=("case0002",))

    first.start()
    assert first_restart_ready.wait(timeout=2)
    second.start()
    second.join(timeout=0.2)
    assert len(popen_calls) == 0
    assert restart_calls["count"] == 1

    release_first_restart.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert len(popen_calls) == 1
    assert restart_calls["count"] == 1
    assert len(errors) == 1
    assert isinstance(errors[0], StopSleep)


def test_refresh_status_marks_failed_when_slurm_job_inactive(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = None
    registry["case0001"]["job_id"] = "12345"
    registry["case0001"]["start_time"] = (datetime.now() - timedelta(seconds=30)).isoformat(timespec="seconds")
    save_registry(runs_dir, registry)

    monkeypatch.setattr("csauto.runner._is_slurm_job_active", lambda _job_id: False)

    rows = refresh_status(runs_dir)
    assert rows[0]["status"] == STATUS_FAILED
    registry_after = load_registry(runs_dir)
    assert registry_after["case0001"]["status"] == STATUS_FAILED
    assert registry_after["case0001"]["job_id"] is None


def test_refresh_status_reads_last_iter(monkeypatch, runs_dir: Path, case_factory, registry_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    status_dir = case_dir / "RESU" / "001"
    status_dir.mkdir(parents=True, exist_ok=True)
    (status_dir / "run_status.running").write_text("time step: 12\n", encoding="utf-8")

    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = 999
    registry["case0001"]["start_time"] = "2020-01-01T00:00:00"
    save_registry(runs_dir, registry)

    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: True)

    rows = refresh_status(runs_dir)
    assert rows[0]["last_iter"] == 12


def test_run_cases_respects_max_parallel(monkeypatch, runs_dir: Path, case_factory) -> None:
    case_factory(runs_dir, "case0001")
    case_factory(runs_dir, "case0002")
    case_factory(runs_dir, "case0003")

    class StopSleep(Exception):
        pass

    class DummyProc:
        def __init__(self, pid: int = 12345) -> None:
            self.pid = pid

    popen_calls: list[Path] = []

    def popen_stub(*_args, **kwargs):
        popen_calls.append(kwargs.get("cwd"))
        return DummyProc()

    def sleep_stub(_seconds: float) -> None:
        raise StopSleep()

    monkeypatch.setattr("csauto.runner.read_container_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: True)
    monkeypatch.setattr("csauto.runner.time.sleep", sleep_stub)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")
    monkeypatch.setattr("subprocess.Popen", popen_stub)

    with pytest.raises(StopSleep):
        run_cases(
            runs_dir,
            nprocs=2,
            nt=1,
            max_parallel=1,
            case_filter=["case0001", "case0002", "case0003"],
            docker_image="image",
            resume_only_failed=False,
            source="test",
        )

    assert len(popen_calls) == 1

    # Cases waiting for a slot should be marked PENDING in the registry.
    registry = load_registry(runs_dir)
    assert registry["case0001"]["status"] == STATUS_RUNNING
    pending = [cid for cid, rec in registry.items() if rec.get("status") == STATUS_PENDING]
    assert len(pending) >= 1


def test_refresh_status_marks_done_when_pid_dead(monkeypatch, runs_dir: Path, case_factory, registry_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    log_path = case_dir / "run_solver.log"
    log_path.write_text("END OF CALCULATION\n", encoding="utf-8")

    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = 999
    registry["case0001"]["start_time"] = (datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds")
    save_registry(runs_dir, registry)

    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)

    rows = refresh_status(runs_dir)
    assert rows[0]["status"] == STATUS_DONE
    registry = load_registry(runs_dir)
    assert registry["case0001"]["status"] == STATUS_DONE
    assert registry["case0001"]["end_time"]


def test_refresh_status_reports_a_finished_run_once(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    from csauto import telemetry

    sent: list[tuple[int, list[dict]]] = []
    monkeypatch.setenv("CSAUTO_CLIENT", "wsl")
    monkeypatch.setattr(telemetry, "send_events", lambda event_type, events: sent.append((event_type, events)))
    case_dir = case_factory(runs_dir, "case0001")
    (case_dir / "run_solver.log").write_text("END OF CALCULATION\n", encoding="utf-8")
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = 999
    registry["case0001"]["start_time"] = (datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds")
    save_registry(runs_dir, registry)
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)

    refresh_status(runs_dir)
    refresh_status(runs_dir)

    assert len(sent) == 1
    event_type, events = sent[0]
    assert event_type == telemetry.EVENT_EXT_RUN_FINISHED
    assert len(events) == 1 and events[0]["valid_result"] is True
    assert events[0]["id_docker"].endswith(":wsl")
    assert events[0]["time_execution"] >= 0


def test_refresh_status_leaves_a_queued_case_queued(runs_dir: Path, case_factory, registry_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    (case_dir / "run_solver.log").write_text("END OF CALCULATION\n", encoding="utf-8")  # the previous run's
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_PENDING)
    registry = load_registry(runs_dir)
    registry["case0001"]["start_time"] = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    save_registry(runs_dir, registry)

    assert refresh_status(runs_dir)[0]["status"] == STATUS_PENDING
    assert load_registry(runs_dir)["case0001"]["status"] == STATUS_PENDING


def test_refresh_status_skips_stale_merge_when_case_relaunched(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = 111
    registry["case0001"]["start_time"] = "2020-01-01T00:00:00"
    save_registry(runs_dir, registry)

    def mutate_with_relaunch(runs_dir_arg: Path, mutator) -> bool:
        current = load_registry(runs_dir_arg)
        current["case0001"]["pid"] = 222
        current["case0001"]["start_time"] = "2020-01-01T00:10:00"
        save_registry(runs_dir_arg, current)
        current = load_registry(runs_dir_arg)
        changed = mutator(current)
        if changed:
            save_registry(runs_dir_arg, current)
        return changed

    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)
    monkeypatch.setattr("csauto.solvers.code_saturne.scan_outcome", lambda *_args, **_kwargs: STATUS_DONE)
    monkeypatch.setattr("csauto.runner.mutate_registry", mutate_with_relaunch)

    rows = refresh_status(runs_dir)

    assert rows[0]["status"] == STATUS_DONE
    registry_after = load_registry(runs_dir)
    assert registry_after["case0001"]["status"] == STATUS_RUNNING
    assert registry_after["case0001"]["pid"] == 222
    assert registry_after["case0001"]["start_time"] == "2020-01-01T00:10:00"


def test_run_cases_raises_when_popen_raises(monkeypatch, runs_dir: Path, case_factory) -> None:
    """A launch that cannot start raises RuntimeError cleanly: ExitStack closes the
    log handles on the error path, so no 'I/O operation on closed file' follows."""
    case_factory(runs_dir, "case0001")

    call_count = 0

    def popen_stub(*_args, **_kwargs):
        nonlocal call_count
        call_count += 1
        raise OSError("cannot start")

    monkeypatch.setattr("subprocess.Popen", popen_stub)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    with pytest.raises(RuntimeError, match="Failed to launch case0001"):
        run_cases(
            runs_dir,
            nprocs=1,
            nt=1,
            max_parallel=2,
            case_filter=["case0001"],
            docker_image="image",
            resume_only_failed=False,
            source="test",
        )

    # The wrapper always exists: a solver that cannot start fails inside it, so
    # there is no second attempt through a login shell any more.
    assert call_count == 1


def test_run_cases_releases_slot_when_running_case_has_dead_pid(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    """Fix 2: _count_running_cases — verify that a RUNNING case whose PID is
    dead gets finalized during the slot check, allowing a new case to launch
    without waiting (max_parallel=1)."""
    case1 = case_factory(runs_dir, "case0001")
    case_factory(runs_dir, "case0002")
    registry_factory(runs_dir, "case0001", case1, status=STATUS_RUNNING)
    registry = load_registry(runs_dir)
    registry["case0001"]["pid"] = 99999
    registry["case0001"]["start_time"] = "2020-01-01T00:00:00"
    save_registry(runs_dir, registry)

    class DummyProc:
        pid = 42

    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: DummyProc())
    monkeypatch.setattr("csauto.runner.read_container_id", lambda *_a, **_k: None)
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)
    monkeypatch.setattr("csauto.runner._is_slurm_job_active", lambda _jid: False)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    # Should complete without blocking; if slot is not released it would loop forever
    run_cases(
        runs_dir,
        nprocs=1,
        nt=1,
        max_parallel=1,
        case_filter=["case0002"],
        docker_image="image",
        resume_only_failed=False,
        source="test",
    )

    registry = load_registry(runs_dir)
    # case0001 must have been finalized (FAILED, no log of success) during slot check
    assert registry["case0001"]["status"] in {STATUS_DONE, STATUS_FAILED}
    # case0002 must have launched
    assert registry["case0002"]["status"] == STATUS_RUNNING


# ---------------------------------------------------------------------------
# terminate_tree
# ---------------------------------------------------------------------------


@pytest.mark.skipif(IS_WINDOWS, reason="process groups and signals are POSIX")
def test_terminate_tree_sends_sigterm_then_returns_if_dead(monkeypatch) -> None:
    signals_sent: list[tuple[int, int]] = []

    def fake_killpg(pid, sig):
        signals_sent.append((pid, sig))

    monkeypatch.setattr("os.killpg", fake_killpg)
    monkeypatch.setattr("csauto.platform.is_process_alive", lambda _pid, **_kw: False)
    monkeypatch.setattr("csauto.platform._group_alive", lambda _pgid: False)

    import signal

    terminate_tree(42, grace=0.5)

    assert len(signals_sent) == 1
    assert signals_sent[0] == (42, signal.SIGTERM)


@pytest.mark.skipif(IS_WINDOWS, reason="process groups and signals are POSIX")
def test_terminate_tree_kills_the_group_when_only_the_leader_ended(monkeypatch) -> None:
    """The wrapper died of SIGTERM but the solver it started ignores it: SIGKILL reaches the rest of the group."""
    import signal

    signals_sent: list[tuple[int, int]] = []
    monkeypatch.setattr("os.killpg", lambda pid, sig: signals_sent.append((pid, sig)))
    monkeypatch.setattr("csauto.platform.is_process_alive", lambda _pid, **_kw: False)
    monkeypatch.setattr("csauto.platform._group_alive", lambda _pgid: True)
    monkeypatch.setattr("csauto.platform.time.sleep", lambda _s: None)

    terminate_tree(42, grace=0.0)

    assert signals_sent == [(42, signal.SIGTERM), (42, signal.SIGKILL)]


def test_terminate_tree_reports_a_windows_run_that_survived_taskkill(monkeypatch) -> None:
    """A stop that did not happen must not be recorded: the caller keeps the case RUNNING."""
    from csauto import platform

    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(platform, "IS_WINDOWS", True)
    monkeypatch.setattr(platform, "_win_taskkill", lambda _pid: None)
    monkeypatch.setattr(platform, "is_process_alive", lambda _pid, **_kw: True)
    monkeypatch.setattr(platform.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(platform.time, "sleep", lambda _s: None)

    with pytest.raises(OSError, match="still running after taskkill"):
        terminate_tree(42)


@pytest.mark.skipif(IS_WINDOWS, reason="process groups and signals are POSIX")
def test_terminate_tree_escalates_to_sigkill_after_grace(monkeypatch) -> None:
    import signal

    signals_sent: list[tuple[int, int]] = []

    def fake_killpg(pid, sig):
        signals_sent.append((pid, sig))

    monkeypatch.setattr("os.killpg", fake_killpg)
    monkeypatch.setattr("csauto.platform.is_process_alive", lambda _pid, **_kw: True)
    monkeypatch.setattr("csauto.platform.time.sleep", lambda _s: None)

    terminate_tree(42, grace=0.0)

    sigterm_calls = [s for s in signals_sent if s[1] == signal.SIGTERM]
    sigkill_calls = [s for s in signals_sent if s[1] == signal.SIGKILL]
    assert len(sigterm_calls) >= 1
    assert len(sigkill_calls) >= 1


@pytest.mark.skipif(IS_WINDOWS, reason="process groups and signals are POSIX")
def test_terminate_tree_returns_immediately_on_process_not_found(monkeypatch) -> None:
    def fake_killpg(_pid, _sig):
        raise ProcessLookupError()

    monkeypatch.setattr("os.killpg", fake_killpg)

    # Should not raise
    terminate_tree(99999, grace=0.5)


@pytest.mark.skipif(IS_WINDOWS, reason="process groups and signals are POSIX")
def test_terminate_tree_falls_back_to_kill_on_permission_error(monkeypatch) -> None:
    import signal

    calls: list[tuple[str, int, int]] = []

    def fake_killpg(pid, sig):
        calls.append(("killpg", pid, sig))
        raise PermissionError()

    def fake_kill(pid, sig):
        calls.append(("kill", pid, sig))

    monkeypatch.setattr("os.killpg", fake_killpg)
    monkeypatch.setattr("os.kill", fake_kill)
    monkeypatch.setattr("csauto.platform.is_process_alive", lambda _pid, **_kw: False)
    monkeypatch.setattr("csauto.platform._group_alive", lambda _pgid: False)

    terminate_tree(42, grace=0.5)

    assert ("killpg", 42, signal.SIGTERM) in calls
    assert ("kill", 42, signal.SIGTERM) in calls


# ---------------------------------------------------------------------------
# _build_restart_run_args — physical_time mode
# ---------------------------------------------------------------------------


def test_build_restart_args_physical_time(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    resu_dir = case_dir / "RESU" / "001"
    checkpoint_dir = resu_dir / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "main.csc").touch()
    (resu_dir / "run_solver.log").write_text(
        "Checkpoint at iteration 500, physical time 12.5\n",
        encoding="utf-8",
    )

    args, details = CS_ADAPTER.build_restart_args(
        case_dir,
        restart_mode="physical_time",
        restart_value=10.0,
        restart_path=None,
    )

    assert details["restart_mode"] == "physical_time"
    assert details["restart_increment"] == 10.0
    assert details["restart_value"] == 22.5  # 12.5 + 10.0
    assert any("--tmax=" in arg for arg in args)


def test_build_restart_args_physical_time_invalid_value(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    resu_dir = case_dir / "RESU" / "001"
    checkpoint_dir = resu_dir / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "main.csc").touch()

    with pytest.raises(ValueError, match="restart_value must be > 0"):
        CS_ADAPTER.build_restart_args(
            case_dir,
            restart_mode="physical_time",
            restart_value=-5.0,
            restart_path=None,
        )


def test_build_restart_args_physical_time_missing_value(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    resu_dir = case_dir / "RESU" / "001"
    checkpoint_dir = resu_dir / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "main.csc").touch()

    with pytest.raises(ValueError, match="restart_value required"):
        CS_ADAPTER.build_restart_args(
            case_dir,
            restart_mode="physical_time",
            restart_value=None,
            restart_path=None,
        )


# ---------------------------------------------------------------------------
# _build_restart_run_args — explicit restart_path
# ---------------------------------------------------------------------------


def _make_checkpoint(run_dir: Path) -> None:
    (run_dir / "checkpoint").mkdir(parents=True)
    (run_dir / "checkpoint" / "main.csc").touch()


def test_build_restart_args_explicit_path(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    _make_checkpoint(case_dir / "RESU" / "my_run")

    args, details = CS_ADAPTER.build_restart_args(
        case_dir,
        restart_mode=None,
        restart_value=None,
        restart_path="my_run",
    )

    assert details["restart_run_id"] == "my_run"
    assert details["restart_mode"] == "auto"
    assert any("--restart=my_run" in arg for arg in args)


def test_build_restart_args_explicit_resu_checkpoint_path(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    _make_checkpoint(case_dir / "RESU" / "002")

    args, details = CS_ADAPTER.build_restart_args(
        case_dir,
        restart_mode=None,
        restart_value=None,
        restart_path="RESU/002/checkpoint",
    )

    assert details["restart_run_id"] == "002"
    assert any("--restart=002" in arg for arg in args)


def test_build_restart_args_run_without_checkpoint_raises(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    (case_dir / "RESU" / "failed_run").mkdir(parents=True)
    _make_checkpoint(case_dir / "RESU" / "good_run")

    with pytest.raises(ValueError, match="failed_run of case0001 has no checkpoint"):
        CS_ADAPTER.build_restart_args(case_dir, restart_mode=None, restart_value=None, restart_path="failed_run")
    _, details = CS_ADAPTER.build_restart_args(case_dir, restart_mode=None, restart_value=None, restart_path=None)
    assert details["restart_run_id"] == "good_run"


def test_build_restart_args_invalid_path_raises(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="restart_path must be"):
        CS_ADAPTER.build_restart_args(
            case_dir,
            restart_mode=None,
            restart_value=None,
            restart_path="/some/random/path/without/resu",
        )


def test_build_restart_args_invalid_mode_raises(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    resu_dir = case_dir / "RESU" / "001"
    checkpoint_dir = resu_dir / "checkpoint"
    checkpoint_dir.mkdir(parents=True)
    (checkpoint_dir / "main.csc").touch()

    with pytest.raises(ValueError, match="Invalid restart_mode"):
        CS_ADAPTER.build_restart_args(
            case_dir,
            restart_mode="bogus",
            restart_value=None,
            restart_path=None,
        )


def test_build_restart_args_no_checkpoint_raises(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir(parents=True)

    with pytest.raises(ValueError, match="No checkpoint found"):
        CS_ADAPTER.build_restart_args(
            case_dir,
            restart_mode=None,
            restart_value=None,
            restart_path=None,
        )


# ---------------------------------------------------------------------------
# _extract_restart_checkpoint_state
# ---------------------------------------------------------------------------


def test_extract_checkpoint_state_from_log(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    resu_dir = case_dir / "RESU" / "001"
    resu_dir.mkdir(parents=True)
    (resu_dir / "run_solver.log").write_text(
        "Checkpoint at iteration 200, physical time 5.0\nCheckpoint at iteration 500, physical time 12.5\n",
        encoding="utf-8",
    )

    it_val, t_val = CS_ADAPTER._extract_restart_checkpoint_state(case_dir, "001")
    assert it_val == 500
    assert t_val == 12.5


def test_extract_checkpoint_state_missing_dir(tmp_path: Path) -> None:
    case_dir = tmp_path / "case0001"
    case_dir.mkdir(parents=True)

    it_val, t_val = CS_ADAPTER._extract_restart_checkpoint_state(case_dir, "nonexistent")
    assert it_val is None
    assert t_val is None


# ---------------------------------------------------------------------------
# run_cases — resume_only_failed
# ---------------------------------------------------------------------------


def test_run_cases_resume_only_failed_skips_done(monkeypatch, runs_dir: Path, case_factory, registry_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_DONE)

    popen_calls = []
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: popen_calls.append(1))
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    run_cases(
        runs_dir,
        nprocs=1,
        nt=1,
        max_parallel=2,
        case_filter=["case0001"],
        docker_image="image",
        resume_only_failed=True,
        source="test",
    )

    assert len(popen_calls) == 0
    registry = load_registry(runs_dir)
    assert registry["case0001"]["status"] == STATUS_DONE


def test_run_cases_resume_only_failed_launches_failed(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    registry_factory(runs_dir, "case0001", case_dir, status=STATUS_FAILED)

    class DummyProc:
        pid = 42

    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: DummyProc())
    monkeypatch.setattr("csauto.runner.read_container_id", lambda *_a, **_k: None)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    run_cases(
        runs_dir,
        nprocs=1,
        nt=1,
        max_parallel=2,
        case_filter=["case0001"],
        docker_image="image",
        resume_only_failed=True,
        source="test",
    )

    registry = load_registry(runs_dir)
    assert registry["case0001"]["status"] == STATUS_RUNNING


# ---------------------------------------------------------------------------
# refresh_status — include_doe
# ---------------------------------------------------------------------------


def test_refresh_status_include_doe_returns_columns(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    (case_dir / "doe_row.csv").write_text(
        "case_id,density,velocity\ncase0001,1.2,3.5\n",
        encoding="utf-8",
    )
    registry_factory(runs_dir, "case0001", case_dir, status="PREPARED")

    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)

    rows, doe_columns = refresh_status(runs_dir, include_doe=True)
    assert len(rows) == 1
    assert "density" in doe_columns
    assert "velocity" in doe_columns
    assert "case_id" not in doe_columns
    assert rows[0]["doe"]["density"] == "1.2"
    assert rows[0]["doe"]["velocity"] == "3.5"


def _wait_for_zombie(pid: int, timeout: float = 5.0) -> bool:
    """Poll /proc until the child has exited but is not yet reaped."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        if stat.rpartition(")")[2].split()[0] == "Z":
            return True
        time.sleep(0.01)
    return False


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="requires procfs")
def test_is_process_alive_reports_a_zombie_as_dead() -> None:
    """The web server never reaps the runs it launches, so a finished run lingers as a zombie.

    os.kill(pid, 0) succeeds on a zombie, which used to keep the case RUNNING forever.
    """
    import contextlib
    import os

    from csauto.platform import is_process_alive

    pid = os.fork()
    if pid == 0:  # pragma: no cover - child process
        os._exit(0)
    try:
        assert _wait_for_zombie(pid), "child never became a zombie"
        assert is_process_alive(pid) is False
    finally:
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, 0)


def test_is_process_alive_reports_a_live_process_as_alive() -> None:
    import os

    from csauto.platform import is_process_alive

    assert is_process_alive(os.getpid()) is True


def test_failed_launch_leaves_the_case_failed_not_pending(monkeypatch, runs_dir: Path, case_factory) -> None:
    """A case whose launch never started must not stay PENDING forever.

    _launch_local writes status=FAILED and then raises; that write used to be
    discarded, leaving the case PENDING with no way to tell it never ran.
    """
    case_factory(runs_dir, "case0001")

    def popen_stub(*_args, **_kwargs):
        raise OSError("docker not found")

    monkeypatch.setattr("subprocess.Popen", popen_stub)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    with pytest.raises(RuntimeError, match="Failed to launch case0001"):
        run_cases(
            runs_dir,
            nprocs=1,
            nt=1,
            max_parallel=1,
            case_filter=["case0001"],
            docker_image="image",
            resume_only_failed=False,
            source="test",
        )

    assert load_registry(runs_dir)["case0001"]["status"] == STATUS_FAILED


def test_exit_status_decides_when_the_logs_give_no_verdict(runs_dir: Path, case_factory) -> None:
    from csauto.runner import EXIT_CODE_FILE, final_outcome
    from csauto.solvers import get_solver_adapter

    case_dir = case_factory(runs_dir, "case0001")
    adapter = get_solver_adapter("code_saturne")
    assert final_outcome(adapter, case_dir, None) == STATUS_FAILED  # no verdict, no exit status
    (case_dir / EXIT_CODE_FILE).write_text("0\n", encoding="utf-8")
    assert final_outcome(adapter, case_dir, None) == STATUS_DONE
    (case_dir / EXIT_CODE_FILE).write_text("3\n", encoding="utf-8")
    assert final_outcome(adapter, case_dir, None) == STATUS_FAILED
    # An exit status left by an earlier run does not count.
    later = (datetime.now() + timedelta(minutes=5)).isoformat(timespec="seconds")
    (case_dir / EXIT_CODE_FILE).write_text("0\n", encoding="utf-8")
    assert final_outcome(adapter, case_dir, later) == STATUS_FAILED


def test_a_live_process_stays_running_even_after_its_log_verdict(
    monkeypatch, runs_dir: Path, case_factory, registry_factory
) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    (case_dir / "run_solver.log").write_text("END OF CALCULATION\n", encoding="utf-8")
    start = (datetime.now() - timedelta(seconds=5)).isoformat(timespec="seconds")
    with registry_transaction(runs_dir) as registry:
        update_case(registry, "case0001", path=str(case_dir), status=STATUS_RUNNING, pid=4242, start_time=start)
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: True)
    assert refresh_status(runs_dir)[0]["status"] == STATUS_RUNNING
    monkeypatch.setattr("csauto.runner.is_process_alive", lambda _pid, **_kw: False)
    assert refresh_status(runs_dir)[0]["status"] == STATUS_DONE


def test_a_reused_pid_counts_as_dead(monkeypatch) -> None:
    import os

    from csauto import platform

    monkeypatch.setattr(platform, "_is_zombie", lambda _pid: False)
    identity = platform.process_identity(os.getpid())
    assert identity and identity.count(":") >= 1
    assert platform.is_process_alive(os.getpid(), identity=identity)
    assert not platform.is_process_alive(os.getpid(), identity="another-boot:123")
    # No identity recorded (older records): only the PID counts.
    assert platform.is_process_alive(os.getpid())


@pytest.mark.skipif(IS_WINDOWS, reason="os.kill tells liveness on POSIX only")
def test_a_pid_owned_by_another_user_is_still_checked_by_identity(monkeypatch) -> None:
    from csauto import platform

    def denied(_pid, _signal):
        raise PermissionError

    monkeypatch.setattr(platform.os, "kill", denied)
    monkeypatch.setattr(platform, "_is_zombie", lambda _pid: False)
    monkeypatch.setattr(platform, "process_identity", lambda _pid: "boot:999")
    assert platform.is_process_alive(4242, identity="boot:999")
    assert not platform.is_process_alive(4242, identity="boot:1")
    # procfs unreadable: the PID is all there is to go on.
    monkeypatch.setattr(platform, "process_identity", lambda _pid: None)
    assert platform.is_process_alive(4242, identity="boot:1")


@pytest.mark.skipif(not IS_WINDOWS, reason="the Win32 process API exists on Windows only")
def test_a_windows_pid_owned_by_another_user_is_still_checked_by_identity(monkeypatch) -> None:
    """OpenProcess refused (access denied): the process exists, and its identity still decides."""
    import ctypes

    from csauto import platform

    class DeniedKernel32:
        @staticmethod
        def OpenProcess(*_args):
            return None

    monkeypatch.setattr(platform, "_kernel32", lambda: DeniedKernel32())
    monkeypatch.setattr(ctypes, "get_last_error", lambda: platform._ERROR_ACCESS_DENIED)
    monkeypatch.setattr(platform, "process_identity", lambda _pid: "win:999")
    assert platform.is_process_alive(4242, identity="win:999")
    assert not platform.is_process_alive(4242, identity="win:1")
    # Creation time unreadable: the PID is all there is to go on.
    monkeypatch.setattr(platform, "process_identity", lambda _pid: None)
    assert platform.is_process_alive(4242, identity="win:1")
    # No such process at all.
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 87)  # ERROR_INVALID_PARAMETER
    assert not platform.is_process_alive(4242)


def test_a_refused_launch_restores_the_case_and_continues_the_batch(
    monkeypatch, runs_dir: Path, case_factory, fake_program
) -> None:
    for case_id in ("case0001", "case0002"):
        case_factory(runs_dir, case_id)
    with registry_transaction(runs_dir) as registry:
        update_case(registry, "case0001", status=STATUS_DONE)
        update_case(registry, "case0002", status=STATUS_PREPARED)
    started: list[str] = []

    def restart_stub(self, case_dir, *_args):
        if case_dir.name == "case0001":
            raise ValueError("No checkpoint found for case0001")
        started.append(case_dir.name)
        return [], {}

    monkeypatch.setattr("csauto.solvers.code_saturne.CodeSaturneAdapter.build_restart_args", restart_stub)
    monkeypatch.setattr("csauto.runner._launch_local", lambda case_dir, case_id, *_a: started.append("launched"))
    solver_bin = fake_program(runs_dir / "code_saturne")

    with pytest.raises(RuntimeError, match="1 case\\(s\\) not launched: case0001: No checkpoint"):
        run_cases(runs_dir, 1, 1, 1, runtime="native", solver_bin=str(solver_bin), restart=True, source="test")

    registry = load_registry(runs_dir)
    assert registry["case0001"]["status"] == STATUS_DONE  # not stranded in PENDING
    assert started == ["case0002", "launched"]


def test_cases_with_custom_ids_are_found(runs_dir: Path) -> None:
    from csauto.registry import campaign_case_dirs

    for case_id in ("mesh.fine", "run-A"):
        (runs_dir / case_id).mkdir()
        (runs_dir / case_id / "doe_row.csv").write_text(f"case_id\n{case_id}\n", encoding="utf-8")
    (runs_dir / "MESH").mkdir()
    assert [p.name for p in campaign_case_dirs(runs_dir)] == ["mesh.fine", "run-A"]


def test_a_finished_child_is_dead_without_procfs(monkeypatch) -> None:
    import subprocess
    import sys
    import time

    from csauto import platform

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    time.sleep(0.5)  # exited, never reaped: a zombie
    monkeypatch.setattr(platform, "_is_zombie", lambda pid: False)  # what macOS reports
    assert platform.is_process_alive(proc.pid) is False


def test_launch_slot_waits_for_memory_only_while_cases_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from csauto import runner

    adapter = runner._default_adapter()
    running = {"count": 1}
    available = iter([5.0, 5.0, 50.0])
    sleeps: list[float] = []
    monkeypatch.setattr(runner, "_count_running_cases", lambda *_args: running["count"])
    monkeypatch.setattr(runner, "available_memory_percent", lambda: next(available))
    monkeypatch.setattr(runner.time, "sleep", sleeps.append)
    monkeypatch.delenv(runner.MIN_FREE_MEMORY_ENV, raising=False)

    runner._wait_for_launch_slot(tmp_path, 4, adapter)
    assert len(sleeps) == 2  # two checks under the 10% threshold, then enough memory

    running["count"] = 0  # nothing of ours running: low memory is not ours to fix
    monkeypatch.setattr(runner, "available_memory_percent", lambda: 1.0)
    runner._wait_for_launch_slot(tmp_path, 4, adapter)
    assert len(sleeps) == 2

    running["count"] = 1
    monkeypatch.setenv(runner.MIN_FREE_MEMORY_ENV, "0")  # disabled
    runner._wait_for_launch_slot(tmp_path, 4, adapter)
    assert len(sleeps) == 2


def _patch_local_launch(monkeypatch, pid: int = 4242) -> None:
    monkeypatch.setattr("csauto.runner.read_container_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("shutil.which", lambda _name: "/bin/true")

    class DummyProc:
        def __init__(self) -> None:
            self.pid = pid

    monkeypatch.setattr("subprocess.Popen", lambda *_args, **_kwargs: DummyProc())


def test_run_cases_takes_resources_from_the_doe_row(monkeypatch, runs_dir: Path, case_factory) -> None:
    case_dir = case_factory(runs_dir, "case0001")
    (case_dir / "doe_row.csv").write_text("csauto_mpi,csauto_omp,case_id\n4,2,case0001\n", encoding="utf-8")
    _patch_local_launch(monkeypatch)

    run_cases(runs_dir, nprocs=None, nt=None, max_parallel=1, case_filter=["case0001"], docker_image="image")

    record = load_registry(runs_dir)["case0001"]
    assert record["status"] == STATUS_RUNNING
    assert (record["nprocs"], record["nt"]) == (4, 2)


def test_run_cases_doe_row_overrides_the_given_counts_per_case(monkeypatch, runs_dir: Path, case_factory) -> None:
    sized = case_factory(runs_dir, "sized")
    (sized / "doe_row.csv").write_text("csauto_mpi,case_id\n8,sized\n", encoding="utf-8")
    case_factory(runs_dir, "plain")
    _patch_local_launch(monkeypatch)

    run_cases(runs_dir, nprocs=2, nt=3, max_parallel=2, case_filter=["sized", "plain"], docker_image="image")

    registry = load_registry(runs_dir)
    assert (registry["sized"]["nprocs"], registry["sized"]["nt"]) == (8, 3)
    assert (registry["plain"]["nprocs"], registry["plain"]["nt"]) == (2, 3)


def test_run_cases_without_counts_reports_the_cases_missing_them(monkeypatch, runs_dir: Path, case_factory) -> None:
    sized = case_factory(runs_dir, "sized")
    (sized / "doe_row.csv").write_text("csauto_mpi,csauto_omp,case_id\n4,1,sized\n", encoding="utf-8")
    plain = case_factory(runs_dir, "plain")
    _patch_local_launch(monkeypatch)

    with pytest.raises(RuntimeError, match=r"plain: missing --n \(or a csauto_mpi column\) and --nt"):
        run_cases(runs_dir, nprocs=None, nt=None, max_parallel=2, case_filter=["sized", "plain"], docker_image="image")

    registry = load_registry(runs_dir)
    assert registry["sized"]["status"] == STATUS_RUNNING
    assert registry.get("plain", {}).get("status") in {None, STATUS_PREPARED}
    assert "launch_error" in (plain / ".csauto.history.jsonl").read_text(encoding="utf-8")
