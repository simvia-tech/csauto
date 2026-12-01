"""Run a command, then write its exit status to a file: `python _exitwrap.py EXIT_FILE COMMAND...`.

csauto starts every local run through this script, on every platform, so the
run's outcome is known even when the solver leaves no verdict of its own.
It is run as a file, not as a module, and imports only the standard library:
it must not depend on what the case folder (its working directory) holds.

A command killed by a signal is recorded as 128 + the signal number, as a
POSIX shell reports it. A command that cannot be started is recorded as 127.
"""

from __future__ import annotations

import subprocess  # nosec B404
import sys

CANNOT_START = 127


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: _exitwrap.py EXIT_FILE COMMAND...", file=sys.stderr)
        return 2
    exit_file, command = argv[0], argv[1:]
    try:
        code = subprocess.call(command)  # nosec B603  # nosemgrep
    except OSError as exc:
        print(f"csauto: cannot start {command[0]}: {exc}", file=sys.stderr)
        code = CANNOT_START
    if code < 0:
        code = 128 - code
    try:
        with open(exit_file, "w", encoding="utf-8") as handle:
            handle.write(f"{code}\n")
    except OSError as exc:
        print(f"csauto: cannot write {exit_file}: {exc}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
