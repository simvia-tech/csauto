"""The solver adapter: everything csauto knows about one solver.

Generic code (runner, DOE generation, CLI, web routes, dashboard) only talks to
a solver through a `SolverAdapter`. Adding a solver means writing one subclass
and registering it in `csauto/solvers/__init__.py`; nothing else changes. Only
`run_argv`, `find_setup_file` and the attributes marked "required" have to be
written; every other member has a working default. `docs/adding-a-solver.md`
walks through it with `stub.py` as the example.
"""

from __future__ import annotations

import re
import shutil
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, NamedTuple

from ..execution import RUNTIME_DOCKER, RUNTIME_NATIVE, RUNTIME_SINGULARITY

if TYPE_CHECKING:
    from ..execution import RuntimeSelection
    from ..maintenance import DoctorItem


class CompareKind(NamedTuple):
    """One comparable file in the Compare panel; the first declared entry is the default."""

    value: str  # name handed to locate_case_file
    label: str


class PerfColumn(NamedTuple):
    """One column of the Timing Snapshot table and of the `csauto perf` CSV export."""

    key: str  # key in the dict returned by parse_performance
    label: str
    kind: str = "text"  # "time" | "int" | "float" | "text"


class ControlAction(NamedTuple):
    """A live control directive offered for running cases, applied by apply_control."""

    name: str
    label: str
    value_label: str = ""  # empty when the action takes no value
    value_kind: str = "int"  # "int" | "float"


class RestartMode(NamedTuple):
    """One way to restart a finished case, offered by the Restart dialog."""

    name: str
    label: str
    value_label: str = ""  # empty when the mode takes no value
    value_kind: str = "int"  # "int" | "float"


class CaseInput(NamedTuple):
    """One kind of file the New Campaign wizard asks for to build a case from scratch."""

    key: str
    label: str
    extensions: tuple[str, ...]  # offered by the file picker, e.g. (".comm",)
    destination: str  # folder relative to the campaign: "TEMPLATE", "TEMPLATE/DATA", "MESH", ...
    required: bool = True
    multiple: bool = False
    rename_to: str = ""  # name a single file must have in the case (e.g. "setup.xml")
    hint: str = ""  # one line shown under the picker


class CaseOption(NamedTuple):
    """A choice for a campaign's cases, offered by New Campaign and above the dashboard's panels.

    csauto keeps it (RUNS/campaign.json), never in the solver's files; "" means automatic.
    """

    key: str
    label: str
    choices: tuple[str, ...]
    hint: str = ""  # one line shown under the choice
    automatic_label: str = "Automatic"  # how the "" choice reads


class SimulationProgress(NamedTuple):
    """How far a run has got towards its end, shown in the status table's Progress column."""

    fraction: float  # 0..1, for sorting
    label: str  # what the column shows, e.g. "12.5 / 30 d (42 %)"


class SetupNote(NamedTuple):
    """A line about a case's main input file, shown by New Campaign and the dashboard."""

    level: str  # "info"; "warn": worth knowing; "error": csauto or the solver cannot run the case so
    text: str


ALL_DASHBOARD_PANELS = ("status", "residuals", "probes", "performance", "compare", "tail", "errors")
ALL_RUNTIMES = (RUNTIME_NATIVE, RUNTIME_DOCKER, RUNTIME_SINGULARITY)
ANOMALY_LABELS = ("error", "warn")
SETUP_NOTE_LEVELS = ("info", "warn", "error")
VALUE_KINDS = ("int", "float")

CAPABILITY_RESIDUALS = "residuals"
CAPABILITY_PROBES = "probes"
CAPABILITY_PERFORMANCE = "performance"
CAPABILITY_COMPARE = "compare"
CAPABILITY_CONTROL = "control"
CAPABILITY_RESTART = "restart"
CAPABILITY_GUI = "gui"
CAPABILITY_SETUP = "setup"  # notes on the cases' input files, or case options

# Panels any run can feed, whatever the solver: status comes from the registry,
# tail and errors from the csauto.stdout / csauto.stderr launcher logs. Every
# other panel is feedable when the capability of the same name is.
GENERIC_PANELS = frozenset({"status", "tail", "errors"})

# Derived from what the adapter implements; declaring them is an error.
_DERIVED_ATTRIBUTES = ("capabilities", "performance_fields", "default_compare_kind")


class SolverAdapter(ABC):
    """Base class of every solver adapter. See the module docstring."""

    # Required: identity, binaries and results folder.
    name: ClassVar[str]  # value of `solver` in csauto.toml
    native_bin_name: ClassVar[str]  # executable looked up in PATH by the native runtime
    container_bin_name: ClassVar[str]  # executable started inside docker/apptainer images
    default_docker_image: ClassVar[str]  # docker image used when csauto.toml sets none
    results_dirname: ClassVar[str]  # results folder inside each case, e.g. "RESU"
    dashboard_panels: ClassVar[tuple[str, ...]]  # dashboard tabs, in ALL_DASHBOARD_PANELS order

    # How the VS Code extension offers the solver when creating a campaign.
    description: ClassVar[str] = ""  # one line; an adapter without one is not offered (test solvers)
    example_dir: ClassVar[str] = ""  # folder under examples/ a new campaign can start from
    case_inputs: ClassVar[tuple[CaseInput, ...]] = ()  # the files a case is built from, by assemble_case
    case_options: ClassVar[tuple[CaseOption, ...]] = ()  # settings of the cases, read by campaign_settings

    # Launch.
    supported_runtimes: ClassVar[frozenset[str]] = frozenset(ALL_RUNTIMES)
    # Where the campaign folder is mounted inside containers. Keep it out of
    # the image user's home (the solver's dotfiles would land in the campaign)
    # and away from host paths such as /mnt (WSL drives, data disks).
    container_root: ClassVar[str] = "/csauto"
    # Shell commands run inside containers before the solver, for images whose
    # environment must be activated first (e.g. "source /opt/activate.sh").
    container_setup: ClassVar[str] = ""

    # Case files.
    shared_dir_names: ClassVar[tuple[str, ...]] = ()  # folders next to TEMPLATE shared by every case
    readonly_shared_dir_names: ClassVar[frozenset[str]] = frozenset()  # mounted read-only in containers
    template_input_names: ClassVar[frozenset[str]] = frozenset()  # template files never rendered

    # Logs. Names are resolved by locate_case_file; tail_file_names may use globs.
    tail_file_names: ClassVar[tuple[str, ...]] = ("csauto.stdout", "csauto.stderr")  # Log Tail, best first
    anomaly_file_names: ClassVar[tuple[str, ...]] = ("csauto.stderr", "csauto.stdout")  # Recent Errors
    # (label, pattern) pairs added to logs.GENERIC_ANOMALY_PATTERNS; label is one of ANOMALY_LABELS.
    anomaly_patterns: ClassVar[tuple[tuple[str, re.Pattern[str]], ...]] = ()
    anomaly_ignore_patterns: ClassVar[tuple[re.Pattern[str], ...]] = ()  # lines never reported
    cleanup_log_names: ClassVar[frozenset[str]] = frozenset({"csauto.stdout", "csauto.stderr"})

    # Dashboard declarations.
    performance_columns: ClassVar[tuple[PerfColumn, ...]] = ()
    compare_kinds: ClassVar[tuple[CompareKind, ...]] = ()
    control_actions: ClassVar[tuple[ControlAction, ...]] = ()
    restart_modes: ClassVar[tuple[RestartMode, ...]] = ()
    default_residual_columns: ClassVar[tuple[str, ...]] = ()  # plotted first, when present
    logo_file: ClassVar[Path | None] = None  # SVG shown in the dashboard header
    logo_dark_file: ClassVar[Path | None] = None  # its variant for dark themes
    icon_file: ClassVar[Path | None] = None  # square SVG used as the dashboard's favicon

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for derived in _DERIVED_ATTRIBUTES:
            if derived in cls.__dict__:
                raise TypeError(
                    f"{cls.__name__} must not declare {derived!r}: it is derived "
                    f"from what the adapter implements (see docs/adding-a-solver.md)."
                )
        for label, _pattern in cls.anomaly_patterns:
            if label not in ANOMALY_LABELS:
                raise TypeError(f"{cls.__name__}.anomaly_patterns: unknown label {label!r} (use {ANOMALY_LABELS})")
        for option in (*cls.control_actions, *cls.restart_modes):
            if option.value_kind not in VALUE_KINDS:
                raise TypeError(f"{cls.__name__}: {option.name!r} has value_kind {option.value_kind!r}")
        unknown = set(cls.supported_runtimes) - set(ALL_RUNTIMES)
        if unknown:
            raise TypeError(f"{cls.__name__}.supported_runtimes: unknown runtimes {sorted(unknown)}")

    def _provides(self, method_name: str) -> bool:
        """True when the adapter defines its own version instead of the base default."""
        return getattr(type(self), method_name) is not getattr(SolverAdapter, method_name)

    @property
    def capabilities(self) -> frozenset[str]:
        """What this adapter can do, derived from what it provides.

        A capability is either a redefined method or a non-empty declaration.
        The dashboard uses them to show actions, the API to refuse the rest.
        """
        caps: set[str] = set()
        if self._provides("find_residuals_files") or self._provides("parse_live_residuals"):
            caps.add(CAPABILITY_RESIDUALS)
        if self._provides("list_probe_files"):
            caps.add(CAPABILITY_PROBES)
        if self._provides("build_restart_args"):
            caps.add(CAPABILITY_RESTART)
        if self._provides("gui_argv"):
            caps.add(CAPABILITY_GUI)
        if self.compare_kinds:
            caps.add(CAPABILITY_COMPARE)
        if self.performance_columns:
            caps.add(CAPABILITY_PERFORMANCE)
        if self.control_actions:
            caps.add(CAPABILITY_CONTROL)
        if self._provides("setup_notes") or self.case_options:
            caps.add(CAPABILITY_SETUP)
        return frozenset(caps)

    @property
    def default_compare_kind(self) -> str:
        """The first declared compare kind, so CLI/API defaults follow the UI order."""
        return self.compare_kinds[0].value if self.compare_kinds else ""

    @property
    def performance_fields(self) -> tuple[str, ...]:
        """CSV export keys, derived from the column metadata so CLI and UI stay consistent."""
        return tuple(column.key for column in self.performance_columns)

    def control_action(self, name: str) -> ControlAction | None:
        return next((action for action in self.control_actions if action.name == name), None)

    def restart_mode(self, name: str) -> RestartMode | None:
        return next((mode for mode in self.restart_modes if mode.name == name), None)

    # Launch.

    @abstractmethod
    def run_argv(self, case_dir: Path, nprocs: int, nt: int, run_args: Sequence[str] | None = None) -> list[str]:
        """Arguments that start a run, after the solver executable.

        The command starts inside the case folder in every runtime, so use
        paths relative to it. `case_dir` is the case folder on this machine,
        for reading its files. `nprocs` is the number of MPI processes and `nt`
        the number of threads per process; ignore what your solver does not
        use. `run_args` are extra arguments, such as those of build_restart_args.
        """

    def native_bin_candidates(self) -> list[Path]:
        """Installations of the solver outside PATH, best first: where the native runtime looks next.

        For installers that do not put the solver on PATH (Windows ones, for
        instance). csauto takes the first that exists, after a PATH lookup of
        native_bin_name; none by default.
        """
        return []

    def prepare_launch(self, case_dir: Path, nprocs: int, nt: int) -> None:
        """Called before each launch, to write derived files or create folders.

        Never modify files that came from the template: `csauto prepare`
        compares them to detect changed cases. Write new files instead.
        """
        return None

    def setup_warnings(self, setup_file: Path) -> list[str]:
        """Problems in a user's input file that they should fix, shown when creating a campaign and at launch.

        Called with the main input file, and with each file picked in New Campaign (return [] for those you
        do not check): assemble_case may already have cleaned the problem from the copy.
        """
        return []

    def setup_notes(self, setup_file: Path, settings: Mapping[str, str] | None = None) -> list[SetupNote]:
        """What to know about a case's main input file (never another picked file), shown with its warnings.

        For example what csauto read from it to run it ("info"), and an "error" note when it could not:
        New Campaign then refuses to create the campaign. `settings` are the campaign's case options
        (default: campaign_settings of the file's folder).
        """
        return []

    def gui_argv(self, setup_path: str) -> list[str]:
        """Arguments that open the solver GUI on `setup_path` (relative to the case folder)."""
        raise ValueError(f"GUI not supported for solver {self.name!r}")

    def build_run_command(
        self,
        case_dir: Path,
        nprocs: int,
        nt: int,
        selection: RuntimeSelection,
        *,
        cidfile: Path | None = None,
        run_args: Sequence[str] | None = None,
        cleanenv: bool = False,
        env_vars: Mapping[str, str] | None = None,
    ) -> list[str]:
        """Wrap `run_argv` for the selected runtime (native, docker or apptainer)."""
        from ..execution import build_runtime_run_command

        return build_runtime_run_command(
            case_dir,
            nprocs,
            nt,
            selection,
            cidfile=cidfile,
            run_args=run_args,
            cleanenv=cleanenv,
            env_vars=env_vars,
            adapter=self,
        )

    def build_gui_command(
        self, case_dir: Path, selection: RuntimeSelection, gui_env: Mapping[str, str] | None = None
    ) -> list[str]:
        """Wrap `gui_argv` for the selected runtime."""
        from ..execution import build_runtime_gui_command

        return build_runtime_gui_command(case_dir, selection, adapter=self, gui_env=gui_env)

    def build_slurm_script(
        self,
        case_dir: Path,
        nprocs: int,
        nt: int,
        selection: RuntimeSelection,
        run_args: Sequence[str] | None = None,
        env_vars: Mapping[str, str] | None = None,
    ) -> str | None:
        """A full sbatch script, or None to submit the run command with `sbatch --wrap`."""
        return None

    def mpi_env(self, mpi_exec_options: str | None) -> dict[str, str]:
        """Environment variables that carry `mpi_exec_options` to the solver on Slurm."""
        return {}

    def build_restart_args(
        self,
        case_dir: Path,
        restart_mode: str | None,
        restart_value: int | float | None,
        restart_path: str | None,
    ) -> tuple[list[str], dict[str, Any]]:
        """Extra run arguments for a restart, and details recorded in the case history.

        `restart_mode` is one of `restart_modes`, already validated. Raise
        ValueError with a readable message when the case cannot be restarted.
        """
        raise ValueError(f"Restart not supported for solver {self.name!r}")

    def preflight(self, runs_dir: Path, runtime: str) -> None:
        """Checks run once before a batch of launches; raise to refuse the batch."""
        from ..execution import check_shared_dir_symlinks

        check_shared_dir_symlinks(
            runs_dir, runtime, shared_dirs=self.shared_dir_names, container_root=self.container_root
        )

    # Run state.

    def detect_outcome(self, case_dir: Path, start_time: str | None = None) -> str | None:
        """STATUS_DONE or STATUS_FAILED read from the solver's output, or None.

        Return None while the output gives no verdict. When the run ends with
        no verdict, csauto uses the exit status of the launch command (0 means
        DONE), so solvers with meaningful exit codes need no override. Use
        `start_time` (logs.parse_start_time / logs.is_recent) to ignore files
        left by earlier runs.
        """
        return None

    def read_progress(self, case_dir: Path, start_time: str | None = None) -> int | None:
        """Current iteration or time step, shown as Last Iter in the status table."""
        return None

    def read_simulation_progress(self, case_dir: Path, start_time: str | None = None) -> SimulationProgress | None:
        """How much of its simulated time (or of its iterations) a run has done, when the solver says so."""
        return None

    def read_restart_origin(self, case_dir: Path) -> dict[str, int | float]:
        """Iteration and/or time the latest run restarted from ({"iteration": ..., "time": ...})."""
        return {}

    def read_restart_origins(self, case_dir: Path) -> list[dict[str, int | float]]:
        """Restart origins of every run that restarted from a checkpoint, oldest first."""
        origin = self.read_restart_origin(case_dir)
        return [origin] if origin else []

    def apply_control(
        self,
        case_dir: Path,
        action: str,
        *,
        value: int | float | None = None,
        start_time: str | None = None,
    ) -> dict[str, Any]:
        """Apply one of `control_actions` to a running case; return details for the history."""
        raise ValueError(f"Control actions not supported for solver {self.name!r}")

    # Files and results layout.

    def check_case_options(self, options: Mapping[str, str] | None) -> dict[str, str]:
        """The options given, each one of its `case_options` choices or "" (automatic); ValueError otherwise."""
        declared = {option.key: option for option in self.case_options}
        chosen = {}
        for key, value in (options or {}).items():
            option = declared.get(key)
            if option is None:
                raise ValueError(f"{self.name} has no {key!r} option.")
            value = value.strip()
            if value and value not in option.choices:
                raise ValueError(f"{option.label}: {value!r} is not one of {', '.join(option.choices)}.")
            chosen[key] = value
        return chosen

    def campaign_settings(self, case_dir: Path) -> dict[str, str]:
        """The case options chosen for the campaign `case_dir` belongs to (RUNS/case0001 -> RUNS/campaign.json)."""
        from ..registry import read_campaign_settings

        return read_campaign_settings(case_dir.parent)

    def assemble_case(self, campaign_dir: Path, files: Mapping[str, Sequence[Path]]) -> None:
        """Build a campaign's case from the files picked for each of `case_inputs`.

        Each file is copied to its input's destination (TEMPLATE/ holds the case
        every DOE row copies; shared folders such as MESH/ sit next to it).
        Adapters whose input files reference each other override this to fix
        those references after calling it.
        """
        declared = {spec.key: spec for spec in self.case_inputs}
        unknown = sorted(set(files) - set(declared))
        if unknown:
            raise ValueError(f"{self.name} takes no {', '.join(unknown)} input.")
        (campaign_dir / "TEMPLATE").mkdir(parents=True, exist_ok=True)
        for spec in self.case_inputs:
            picked = [Path(path) for path in files.get(spec.key, ())]
            if spec.required and not picked:
                raise ValueError(f"{spec.label}: pick a file.")
            if len(picked) > 1 and not spec.multiple:
                raise ValueError(f"{spec.label}: pick a single file.")
            destination = campaign_dir / spec.destination
            destination.mkdir(parents=True, exist_ok=True)
            for source in picked:
                if not source.is_file():
                    raise ValueError(f"{spec.label}: {source} is not a file.")
                shutil.copy2(source, destination / (spec.rename_to or source.name))

    @abstractmethod
    def find_setup_file(self, template_dir: Path) -> Path:
        """The solver's main input file in a template or case folder; raise FileNotFoundError if absent."""

    def find_run_config(self, template_dir: Path) -> Path | None:
        """An optional second input file rendered from the DOE row (code_saturne's run.cfg)."""
        return None

    def locate_case_file(self, case_dir: Path, name: str) -> Path | None:
        """Resolve a friendly file name (a log name, a compare kind) to a file of the case.

        The default resolves paths relative to the case folder. Extend it when
        your files live in run folders or under names that change per case.
        """
        from ..pathutil import safe_subpath

        direct = safe_subpath(case_dir, name)
        if direct and direct.is_file():
            return direct
        return None

    def results_root(self, case_dir: Path) -> Path:
        return case_dir / self.results_dirname

    def list_run_dirs(self, case_dir: Path, *, newest_first: bool = True) -> list[Path]:
        """The folders that each hold one run's results. Clean only ever deletes these.

        The default lists the subfolders of results_root, which suits solvers
        that write one folder per run (code_saturne's RESU/<run_id>). Return
        [results_root] when all results go to results_root itself.
        """
        results_root = self.results_root(case_dir)
        if not results_root.is_dir():
            return []
        try:
            run_dirs = [p for p in results_root.iterdir() if p.is_dir()]
            run_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=newest_first)
        except OSError:
            return []
        return run_dirs

    def latest_run_dir(self, case_dir: Path) -> Path | None:
        run_dirs = self.list_run_dirs(case_dir)
        return run_dirs[0] if run_dirs else None

    def find_run_files(self, case_dir: Path, name: str, include_history: bool = False) -> list[Path]:
        """`name` in each run folder: the most recent copy, or with include_history every copy oldest first."""
        candidates = [run_dir / name for run_dir in self.list_run_dirs(case_dir) if (run_dir / name).is_file()]
        if not include_history:
            latest = max(candidates, key=lambda p: p.stat().st_mtime, default=None)
            return [latest] if latest else []
        candidates.sort(key=lambda p: (p.parent.stat().st_mtime, p.stat().st_mtime))
        return candidates

    def list_result_files(self, case_dir: Path, limit: int = 2000, latest_subdir_only: bool = False) -> list[str]:
        """Result files relative to the case folder: those of the latest run, or of every run."""
        run_dirs = self.list_run_dirs(case_dir)
        if latest_subdir_only:
            run_dirs = run_dirs[:1]
        files: list[str] = []
        for run_dir in run_dirs:
            try:
                entries = sorted(run_dir.iterdir())
            except OSError:
                continue
            for path in entries:
                if path.is_file():
                    files.append(path.relative_to(case_dir).as_posix())
                    if len(files) >= limit:
                        return files
        return files

    # Analytics. Each returns empty data by default, which hides nothing but
    # plots nothing; the capability rules above decide what the UI offers.

    def find_residuals_files(self, case_dir: Path, include_history: bool = False) -> list[Path]:
        """CSV files with an `iteration` column and one column per residual."""
        return []

    def parse_live_residuals(self, case_dir: Path) -> tuple[list[str], list[dict[str, str]]]:
        """Residual rows parsed from a log, used when no residual file exists yet.

        Return (columns, rows); every row needs an "iteration" key.
        """
        return [], []

    def list_probe_files(self, case_dir: Path, limit: int = 200) -> list[str]:
        """Probe (time series) names offered by the Probes panel."""
        return []

    def list_profile_files(self, case_dir: Path, limit: int = 200) -> list[str]:
        """Profile (spatial) names offered by the Probes panel."""
        return []

    def locate_probe_files(self, case_dir: Path, probe_ref: str, include_history: bool = False) -> list[Path]:
        """Files holding the probe `probe_ref`: the latest one, or every run's oldest first."""
        return []

    def read_probe_file(self, path: Path, max_rows: int | None = None) -> tuple[list[str], list[dict[str, str]]]:
        """(columns, rows) of one probe file. The default reads a comma-separated CSV.

        Override it to read another format (SERAFIN, MED...) directly. Time
        series need a "t" or "time" column (any case) or an "iteration" column.
        max_rows caps the rows returned: 0 when only the columns are needed.
        """
        from ..probes import read_csv_table

        return read_csv_table(path, max_rows)

    def find_performance_log(self, case_dir: Path) -> Path | None:
        return None

    def parse_performance(self, path: Path) -> dict[str, str | None]:
        """Timing values keyed like `performance_columns`."""
        return {}

    def doctor_checks(
        self,
        runs_dir: Path,
        case_dirs: Sequence[Path],
        *,
        runtime: str | None = None,
        solver_bin: str | None = None,
        singularity_image: str | None = None,
        singularity_bin: str | None = None,
    ) -> list[DoctorItem]:
        """Checks shown by `csauto doctor`; the default verifies each case has a setup file."""
        from ..maintenance import DoctorItem

        missing: list[str] = []
        for case_dir in case_dirs:
            try:
                self.find_setup_file(case_dir)
            except (FileNotFoundError, ValueError):
                missing.append(case_dir.name)
        if missing:
            sample = ", ".join(missing[:5])
            suffix = " ..." if len(missing) > 5 else ""
            return [DoctorItem(level="fail", message=f"solver setup file missing for: {sample}{suffix}")]
        return [DoctorItem(level="ok", message="solver setup file present in every case")]
