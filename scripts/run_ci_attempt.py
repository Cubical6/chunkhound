"""Run one CI pytest attempt and record evidence that it ran to completion.

``run`` executes pytest with the shard plugin and stores the log, junit XML,
exit status and timestamps under ``<evidence>/attempt-N``. ``require`` fails
unless the latest attempt completed with exit status 0 or 1, so collection
errors, interrupts and killed attempts can never be excused by flaky-test relief.
"""

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SHARD_PLUGIN = "scripts.pytest_equal_shard"
COMPLETED_EXIT_STATUSES = {"0", "1"}  # pytest: passed / completed with failures


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _latest_attempt(evidence: Path) -> Path | None:
    """Locate the recorded attempt, if one exists."""
    marker = evidence / "latest-attempt"
    if not marker.is_file():
        return None
    return evidence / marker.read_text(encoding="utf-8").strip()


def _has_junit(junit: Path) -> bool:
    """Check that there is a nonempty test report."""
    return junit.is_file() and junit.stat().st_size > 0


def _completed_status(directory: Path) -> str | None:
    """Read the exit status only when the attempt finished."""
    exit_file = directory / "exit"
    if not (exit_file.is_file() and (directory / "finished").is_file()):
        return None
    return exit_file.read_text(encoding="utf-8").strip()


def run(
    evidence: Path,
    results: Path,
    pytest_arguments: list[str],
    *,
    keep_completed_failure: bool = False,
) -> int:
    """Record an attempt and return its status, optionally reusing a failure."""
    if keep_completed_failure:
        latest = _latest_attempt(evidence)
        if (
            latest is not None
            and _completed_status(latest) == "1"
            and _has_junit(latest / "test-results.xml")
        ):
            sys.stdout.write(
                f"Skipping pytest retry: {latest.name} failed with junit results.\n"
            )
            return 1

    evidence.mkdir(parents=True, exist_ok=True)
    attempt = 1
    while (evidence / f"attempt-{attempt}").exists():
        attempt += 1
    directory = evidence / f"attempt-{attempt}"
    directory.mkdir()
    (evidence / "latest-attempt").write_text(directory.name + "\n", encoding="utf-8")
    results.unlink(missing_ok=True)
    (directory / "started").write_text(_now() + "\n", encoding="utf-8")
    junit = directory / "test-results.xml"
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        SHARD_PLUGIN,
        f"--junit-xml={junit}",
        *pytest_arguments,
    ]
    # The plugin lives in scripts/, which is not a package on sys.path by default.
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(REPO_ROOT), os.environ.get("PYTHONPATH")])
        ),
    }
    with (directory / "pytest.log").open("wb") as log:
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env
        )
        if process.stdout is None:
            raise RuntimeError("pytest stdout pipe was not created")
        for line in process.stdout:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()
            log.write(line)
        status = process.wait()
    if junit.is_file():
        shutil.copyfile(junit, results)
    (directory / "exit").write_text(f"{status}\n", encoding="utf-8")
    (directory / "finished").write_text(_now() + "\n", encoding="utf-8")
    return status


def require(evidence: Path) -> int:
    """Return 0 only if the latest attempt finished with a usable status."""
    directory = _latest_attempt(evidence)
    if directory is None:
        sys.stderr.write(f"No test attempt was recorded in {evidence}\n")
        return 1
    status = _completed_status(directory)
    if status is None:
        sys.stderr.write(f"{directory} did not finish\n")
        return 1
    if not _has_junit(directory / "test-results.xml"):
        sys.stderr.write(f"{directory} produced no junit results\n")
        return 1
    if status not in COMPLETED_EXIT_STATUSES:
        sys.stderr.write(f"{directory} exited with status {status}\n")
        return 1
    return 0


def main() -> int:
    """Dispatch the ``run`` and ``require`` subcommands."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run_parser = commands.add_parser("run")
    run_parser.add_argument("--evidence", required=True, type=Path)
    run_parser.add_argument("--results", required=True, type=Path)
    run_parser.add_argument(
        "--keep-completed-failure",
        action="store_true",
        help="reuse an already completed pytest failure with a nonempty junit report",
    )
    run_parser.add_argument("pytest_arguments", nargs=argparse.REMAINDER)
    require_parser = commands.add_parser("require")
    require_parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "require":
        return require(args.evidence)
    arguments = args.pytest_arguments
    if arguments and arguments[0] == "--":
        arguments = arguments[1:]
    return run(
        args.evidence,
        args.results,
        arguments,
        keep_completed_failure=args.keep_completed_failure,
    )


if __name__ == "__main__":
    raise SystemExit(main())
