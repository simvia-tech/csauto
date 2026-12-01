from __future__ import annotations

import csv
import re
import shutil
import threading
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .platform import is_dir_link, link_dir, remove_dir_link
from .registry import (
    DOE_ROW_FILENAME,
    STATUS_PREPARED,
    read_campaign_solver,
    registry_transaction,
    update_case,
    write_campaign_solver,
)
from .template import (
    ESCAPED_PLACEHOLDER_PATTERN,
    extract_condition_variables,
    extract_placeholders,
    render_template,
)
from .warn import warn


def _default_adapter():
    from .solvers import get_solver_adapter

    return get_solver_adapter(None)


# Columns csauto reads itself. `csauto_mpi` and `csauto_omp` give a case its number of MPI processes and of
# OpenMP threads per process at launch; both may also be used as template placeholders.
RESERVED_COLUMN_PREFIX = "csauto_"
RESOURCE_COLUMNS = {"csauto_mpi": "nprocs", "csauto_omp": "nt"}
RESERVED_COLUMNS = {"case_id", *RESOURCE_COLUMNS}
CASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
DOE_ROW_CACHE_LOCK = threading.RLock()
DOE_ROW_CACHE: dict[Path, dict[str, Any]] = {}


BINARY_SNIFF_BYTES = 8192


def _read_text(path: Path) -> str:
    """Read a template file as UTF-8, keeping any other byte as is (surrogateescape)."""
    return path.read_bytes().decode("utf-8", errors="surrogateescape")


def _write_text(path: Path, text: str) -> None:
    """Write text produced by _read_text, restoring the bytes it kept."""
    path.write_bytes(text.encode("utf-8", errors="surrogateescape"))


def _legacy_form(text: str) -> bytes:
    """How csauto 0.5 wrote a rendered file: LF line endings, non-UTF-8 bytes dropped."""
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8", errors="ignore")


def _is_binary(path: Path) -> bool:
    with path.open("rb") as handle:
        return b"\x00" in handle.read(BINARY_SNIFF_BYTES)


def _is_temp_or_hidden(relative: Path) -> bool:
    """Return True for editor temp files and hidden paths."""
    name = relative.name
    if any(part.startswith(".") for part in relative.parts):
        return True
    if name.endswith(("~", ".swp", ".swo", ".tmp", ".bak", ".orig")):
        return True
    return bool(name.startswith("#") and name.endswith("#"))


def load_doe(doe_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Load the DOE CSV file and return headers and row dictionaries."""
    if not doe_path.is_file():
        raise FileNotFoundError(f"DOE file not found: {doe_path}")

    with doe_path.open(newline="", encoding="utf-8") as csvfile:
        reader = csv.DictReader(csvfile)
        if reader.fieldnames is None:
            raise ValueError("The DOE file has no header row.")

        headers = [name.strip() if name is not None else "" for name in reader.fieldnames]
        rows: list[dict[str, str]] = []
        for raw_row in reader:
            stripped_row = {
                (key.strip() if key is not None else ""): (value.strip() if isinstance(value, str) else value)
                for key, value in raw_row.items()
            }
            normalized = {header: (stripped_row.get(header) or "") for header in headers}
            rows.append(normalized)

    if not rows:
        raise ValueError("The DOE file contains no data rows.")

    return headers, rows


def _resolve_case_id(row: Mapping[str, str], row_index: int) -> str:
    """Return the case identifier for a row or raise if missing."""
    if "case_id" in row:
        case_id = (row.get("case_id") or "").strip()
        if not case_id:
            raise ValueError(f"Missing case_id for row {row_index}")
        if "/" in case_id or "\\" in case_id:
            raise ValueError(f"Invalid case_id (contains path separator) for row {row_index}")
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"Invalid case_id (allowed characters: letters, digits, ., _, -) for row {row_index}")
        return case_id

    return f"case{row_index:04d}"


def _report_unused_columns(headers: Iterable[str], used_columns: set[str], *, strict: bool) -> None:
    """Warn (or fail, in strict mode) for CSV columns not used in the template."""
    unused = [h for h in headers if h not in used_columns and h not in RESERVED_COLUMNS]
    if unused:
        joined = ", ".join(unused)
        if strict:
            raise ValueError(f"DOE columns not used in template: {joined}")
        warn(f"DOE columns not used in template: {joined}")


def _check_reserved_columns(headers: Iterable[str]) -> None:
    """Refuse `csauto_*` columns csauto does not know: a typo must not silently become a plain variable."""
    unknown = [h for h in headers if h.startswith(RESERVED_COLUMN_PREFIX) and h not in RESERVED_COLUMNS]
    if unknown:
        known = ", ".join(sorted(RESOURCE_COLUMNS))
        raise ValueError(
            f"Unknown reserved DOE columns: {', '.join(unknown)} (the {RESERVED_COLUMN_PREFIX}* columns are {known})"
        )


def parse_resource_value(column: str, raw: str | None, case_id: str) -> int | None:
    """The positive integer in a resource column, None when the cell is empty."""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value <= 0 or text != str(value):
        raise ValueError(f"{column} must be a positive integer, got {text!r} for {case_id}")
    return value


def _check_resource_values(headers: Sequence[str], rows: Sequence[Mapping[str, str]]) -> None:
    columns = [h for h in headers if h in RESOURCE_COLUMNS]
    if not columns:
        return
    problems: list[str] = []
    for index, row in enumerate(rows, start=1):
        case_id = _resolve_case_id(row, index)
        for column in columns:
            try:
                parse_resource_value(column, row.get(column), case_id)
            except ValueError as exc:
                problems.append(str(exc))
    if problems:
        shown = "; ".join(problems[:5])
        more = f" (and {len(problems) - 5} more)" if len(problems) > 5 else ""
        raise ValueError(f"Invalid resource values in the DOE: {shown}{more}")


def case_resources(case_dir: Path) -> dict[str, int]:
    """The launch resources a case's DOE row sets: `nprocs` and/or `nt`, only when the cell is filled."""
    values, _columns = read_doe_row(case_dir)
    resources: dict[str, int] = {}
    for column, key in RESOURCE_COLUMNS.items():
        if column not in values:
            continue
        value = parse_resource_value(column, values.get(column), case_dir.name)
        if value is not None:
            resources[key] = value
    return resources


def _write_doe_row(case_dir: Path, headers: Sequence[str], row: Mapping[str, str], case_id: str) -> None:
    """Persist the DOE row used for a generated case."""
    doe_path = case_dir / DOE_ROW_FILENAME
    fieldnames = list(headers)
    if "case_id" not in fieldnames:
        fieldnames.append("case_id")
    row_data = dict(row)
    row_data.setdefault("case_id", case_id)

    with doe_path.open("w", newline="", encoding="utf-8") as csvfile:
        writer = csv.DictWriter(csvfile, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerow(row_data)


def _copy_shared_dir(parent_dir: Path, name: str, source_dir: Path, mesh_mode: str = "symlink") -> None:
    """Copy or symlink a shared folder into the runs directory."""
    dest_dir = parent_dir / name
    if not source_dir.is_dir():
        return  # Shared folders are optional: a case may keep its mesh in its own folder.
    resolved_source = source_dir.resolve()
    if dest_dir.exists() or is_dir_link(dest_dir):
        if is_dir_link(dest_dir):
            try:
                if dest_dir.resolve() == resolved_source:
                    if mesh_mode == "symlink":
                        return
                    remove_dir_link(dest_dir)
                else:
                    raise OSError("symlink points to a different target")
            except OSError:
                warn(f"{dest_dir} already exists (unexpected symlink), skipped.")
                return
        elif dest_dir.is_dir():
            if mesh_mode == "copy":
                return
            warn(f"{dest_dir} already exists as a directory, cannot symlink to it, skipped.")
            return
        else:
            warn(f"{dest_dir} already exists, skipped.")
            return

    if mesh_mode == "symlink":
        try:
            link_dir(dest_dir, resolved_source)
            return
        except OSError as exc:
            warn(f"Could not link {dest_dir} -> {resolved_source} ({exc}), falling back to copy.")

    try:
        shutil.copytree(source_dir, dest_dir)
    except OSError as exc:
        raise OSError(f"Failed to copy {source_dir} -> {dest_dir}: {exc}") from exc


def _collect_render_targets(template_dir: Path, adapter) -> list[tuple[Path, str, set[str], set[str]]]:
    skip_dirs = set(adapter.shared_dir_names)
    targets: list[tuple[Path, str, set[str], set[str]]] = []
    for path in template_dir.rglob("*"):
        if not path.is_file():
            continue
        try:
            relative = path.relative_to(template_dir)
        except ValueError:
            continue
        if relative.name in adapter.template_input_names:
            continue
        if relative.parts and relative.parts[0] in skip_dirs:
            continue
        if _is_temp_or_hidden(relative):
            continue
        try:
            if _is_binary(path):
                continue
            text = _read_text(path)
        except OSError:
            continue
        if "\x00" in text:  # binary past the sniffed head
            continue
        placeholders = extract_placeholders(text)
        cond_vars = extract_condition_variables(text)
        # A file whose only braces are escaped still needs rendering, to drop the backslashes.
        if not placeholders and not cond_vars and not ESCAPED_PLACEHOLDER_PATTERN.search(text):
            continue
        targets.append((relative, text, placeholders, cond_vars))
    return targets


def _expected_doe_values(
    headers: Sequence[str],
    row: Mapping[str, str],
    case_id: str,
) -> dict[str, str]:
    values = {header: str(row.get(header) or "") for header in headers}
    values["case_id"] = case_id
    return values


def _existing_case_matches(
    case_dir: Path,
    template_dir: Path,
    headers: Sequence[str],
    row: Mapping[str, str],
    case_id: str,
    setup_relative: Path,
    setup_text: str,
    run_cfg_relative: Path | None,
    run_cfg_template_text: str | None,
    extra_targets: Sequence[tuple[Path, str, set[str], set[str]]],
) -> bool:
    expected_doe = _expected_doe_values(headers, row, case_id)
    existing_doe, _columns = read_doe_row(case_dir)
    if not existing_doe:
        return False
    if set(existing_doe) != set(expected_doe):
        return False
    for key, value in expected_doe.items():
        if existing_doe.get(key, "") != value:
            return False

    rendered_targets: dict[Path, str] = {
        setup_relative: render_template(setup_text, row, case_id),
    }
    if run_cfg_relative and run_cfg_template_text is not None:
        rendered_targets[run_cfg_relative] = render_template(run_cfg_template_text, row, case_id)
    for rel_path, extra_text, _placeholders_set, _cond_vars in extra_targets:
        rendered_targets[rel_path] = render_template(extra_text, row, case_id)

    for template_path in template_dir.rglob("*"):
        if not template_path.is_file():
            continue
        rel_path = template_path.relative_to(template_dir)
        case_path = case_dir / rel_path
        if not case_path.is_file():
            return False
        if rel_path in rendered_targets:
            try:
                case_text = _read_text(case_path)
            except OSError:
                return False
            if case_text != rendered_targets[rel_path] and _legacy_form(case_text) != _legacy_form(
                rendered_targets[rel_path]
            ):
                return False
            continue
        try:
            if case_path.read_bytes() != template_path.read_bytes():
                return False
        except OSError:
            return False
    return True


def _ensure_registry_case(registry: dict[str, dict[str, Any]], case_id: str, case_dir: Path) -> None:
    record = registry.get(case_id)
    if record is None:
        update_case(
            registry,
            case_id,
            path=str(case_dir),
            status=STATUS_PREPARED,
            nprocs=None,
            nt=None,
            start_time=None,
            end_time=None,
            pid=None,
            last_iter=None,
        )
        return
    if str(record.get("path") or "") != str(case_dir):
        update_case(registry, case_id, path=str(case_dir))


def collect_template_variables(template_dir: Path, adapter=None) -> set[str]:
    """All placeholder and IF-condition variable names used across a template case.

    Covers the solver setup file, the run configuration, and every extra
    render target — the same files `generate_cases` renders.
    """
    adapter = adapter or _default_adapter()
    if not template_dir.is_dir():
        raise FileNotFoundError(f"Template directory not found: {template_dir}")
    setup_text = _read_text(adapter.find_setup_file(template_dir))
    variables = extract_placeholders(setup_text) | extract_condition_variables(setup_text)
    run_cfg_path = adapter.find_run_config(template_dir)
    if run_cfg_path:
        run_cfg_text = _read_text(run_cfg_path)
        variables |= extract_placeholders(run_cfg_text) | extract_condition_variables(run_cfg_text)
    for _, _, extra_placeholders, extra_condition in _collect_render_targets(template_dir, adapter):
        variables |= extra_placeholders | extra_condition
    return variables


def generate_cases(
    headers: Sequence[str],
    rows: Sequence[Mapping[str, str]],
    template_dir: Path,
    output_dir: Path,
    mesh_mode: str = "symlink",
    adapter=None,
    strict: bool = False,
) -> None:
    """Generate case folders for each DOE row."""
    if mesh_mode not in {"copy", "symlink"}:
        raise ValueError(f"Invalid mesh_mode: {mesh_mode!r} (expected copy or symlink)")
    if not template_dir.is_dir():
        raise FileNotFoundError(f"Template directory not found: {template_dir}")

    adapter = adapter or _default_adapter()
    recorded = read_campaign_solver(output_dir)
    if recorded and recorded != adapter.name:
        raise ValueError(f"{output_dir} holds a {recorded} campaign; csauto.toml selects {adapter.name}.")
    template_setup = adapter.find_setup_file(template_dir)

    setup_text = _read_text(template_setup)
    placeholders = extract_placeholders(setup_text)
    condition_vars = extract_condition_variables(setup_text)
    variables_by_file: dict[str, set[str]] = {template_setup.name: placeholders | condition_vars}
    run_cfg_path = adapter.find_run_config(template_dir)
    run_cfg_template_text: str | None = None
    run_cfg_placeholders: set[str] = set()
    run_cfg_condition_vars: set[str] = set()
    run_cfg_relative: Path | None = None
    if run_cfg_path:
        run_cfg_template_text = _read_text(run_cfg_path)
        run_cfg_relative = run_cfg_path.relative_to(template_dir)
        run_cfg_placeholders = extract_placeholders(run_cfg_template_text)
        run_cfg_condition_vars = extract_condition_variables(run_cfg_template_text)
        placeholders |= run_cfg_placeholders
        condition_vars |= run_cfg_condition_vars
        variables_by_file[run_cfg_relative.as_posix()] = run_cfg_placeholders | run_cfg_condition_vars

    extra_targets = _collect_render_targets(template_dir, adapter)
    for rel_path, _, extra_placeholders, extra_condition in extra_targets:
        placeholders |= extra_placeholders
        condition_vars |= extra_condition
        variables_by_file[rel_path.as_posix()] = extra_placeholders | extra_condition

    header_set = set(headers)
    required_columns = placeholders | condition_vars
    missing_columns = sorted(name for name in required_columns if name not in header_set)
    if missing_columns:
        where = "; ".join(
            f"{name} in {', '.join(sorted(f for f, names in variables_by_file.items() if name in names))}"
            for name in missing_columns
        )
        example = missing_columns[0]
        raise ValueError(
            f"Variables without matching DOE columns: {where}. Add the column to the DOE, or write "
            f"\\{{{example}}} in the template to keep a literal {{{example}}} (for example in Python code)."
        )

    _check_reserved_columns(headers)
    _check_resource_values(headers, rows)
    _report_unused_columns(headers, required_columns, strict=strict)
    output_dir.mkdir(parents=True, exist_ok=True)
    # Recorded before any case exists, so commands always know the campaign's solver.
    write_campaign_solver(output_dir, adapter.name)

    setup_relative = template_setup.relative_to(template_dir)
    shared_root = template_dir.parent
    for shared_name in adapter.shared_dir_names:
        _copy_shared_dir(output_dir, shared_name, shared_root / shared_name, mesh_mode=mesh_mode)

    with registry_transaction(output_dir) as registry:
        seen_case_ids: set[str] = set()
        for index, row in enumerate(rows, start=1):
            case_id = _resolve_case_id(row, index)
            if case_id in seen_case_ids:
                raise ValueError(f"Duplicate case_id in DOE: {case_id}")
            seen_case_ids.add(case_id)
            case_dir = output_dir / case_id
            if case_dir.exists():
                if not case_dir.is_dir():
                    raise FileExistsError(f"Output path already exists and is not a directory: {case_dir}")
                if not _existing_case_matches(
                    case_dir,
                    template_dir,
                    headers,
                    row,
                    case_id,
                    setup_relative,
                    setup_text,
                    run_cfg_relative,
                    run_cfg_template_text,
                    extra_targets,
                ):
                    raise FileExistsError(f"Existing case differs from current DOE/template content: {case_dir}")
                _ensure_registry_case(registry, case_id, case_dir)
                continue

            # Render everything first: a bad DOE value must not leave a half-made case behind.
            rendered_files = {setup_relative: render_template(setup_text, row, case_id)}
            if run_cfg_template_text and run_cfg_relative:
                rendered_files[run_cfg_relative] = render_template(run_cfg_template_text, row, case_id)
            for rel_path, extra_text, _placeholders_set, _ in extra_targets:
                rendered_files[rel_path] = render_template(extra_text, row, case_id)
            shutil.copytree(template_dir, case_dir)
            for rel_path, text in rendered_files.items():
                _write_text(case_dir / rel_path, text)
            _write_doe_row(case_dir, headers, row, case_id)
            _ensure_registry_case(registry, case_id, case_dir)


def read_doe_row(case_dir: Path) -> tuple[dict[str, str], list[str]]:
    """Read the stored DOE row for a case (values and column order)."""
    doe_path = case_dir / DOE_ROW_FILENAME
    try:
        stat = doe_path.stat()
    except OSError:
        with DOE_ROW_CACHE_LOCK:
            DOE_ROW_CACHE.pop(doe_path, None)
        return {}, []
    cache_key = doe_path
    mtime = stat.st_mtime
    size = stat.st_size
    with DOE_ROW_CACHE_LOCK:
        cached = DOE_ROW_CACHE.get(cache_key)
        if cached and cached.get("mtime") == mtime and cached.get("size") == size:
            return dict(cached.get("values") or {}), list(cached.get("columns") or [])
    values: dict[str, str] = {}
    columns: list[str] = []
    try:
        with doe_path.open(newline="", encoding="utf-8", errors="ignore") as handle:
            reader = csv.DictReader(handle)
            if reader.fieldnames is not None:
                columns = [f.strip() for f in reader.fieldnames if f is not None]
                for row in reader:
                    for key, val in row.items():
                        if key is None:
                            continue
                        values[key.strip()] = val.strip() if isinstance(val, str) else str(val)
                    break
    except OSError:
        with DOE_ROW_CACHE_LOCK:
            cached = DOE_ROW_CACHE.get(cache_key)
            if cached:
                return dict(cached.get("values") or {}), list(cached.get("columns") or [])
        return {}, []
    with DOE_ROW_CACHE_LOCK:
        DOE_ROW_CACHE[cache_key] = {
            "mtime": mtime,
            "size": size,
            "values": values,
            "columns": columns,
        }
    return dict(values), list(columns)
