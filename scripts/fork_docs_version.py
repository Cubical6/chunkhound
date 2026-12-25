# /// script
# requires-python = ">=3.11"
# dependencies = ["hatch-vcs"]
# ///

"""Resolve the public package version from the current checkout's Git history."""

import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

from setuptools_scm import get_version  # type: ignore[import-not-found]

GIT_TIMEOUT = 30


def _run_git(command: list[str], label: str) -> subprocess.CompletedProcess[str]:
    """Run a history check without leaking command arguments in diagnostics."""
    try:
        return subprocess.run(
            command, check=False, capture_output=True, text=True, timeout=GIT_TIMEOUT
        )
    except OSError:
        raise RuntimeError(f"{label}: install Git and ensure it is on PATH") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{label}: no answer within {GIT_TIMEOUT} s") from None


def resolve_docs_version() -> str:
    """Return the package version without local metadata, using complete history.

    Raises:
        RuntimeError: When the history or package configuration cannot yield a version.
    """
    history = _run_git(["git", "rev-parse", "--is-shallow-repository"], "git rev-parse")
    if history.returncode:
        raise RuntimeError(
            f"git rev-parse: exit {history.returncode}; use a Git checkout"
        )
    if history.stdout.strip() == "true":
        raise RuntimeError(
            "shallow Git history; use fetch-depth: 0 or fetch --unshallow"
        )

    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    try:
        config = tomllib.loads(project.read_text(encoding="utf-8"))
        options = config["tool"]["hatch"]["version"]["raw-options"]
        describe = shlex.split(options["scm"]["git"]["describe_command"])
    except (OSError, KeyError, ValueError) as error:
        raise RuntimeError("check the package version configuration") from error

    tags = _run_git(describe, "git describe")
    if tags.returncode:
        raise RuntimeError(
            f"git describe: exit {tags.returncode}; no reachable version tag found; "
            "fetch the upstream version tags"
        )

    try:
        version: str = get_version(search_parent_directories=True, **options)
    except (LookupError, ValueError) as error:
        raise RuntimeError(
            "check the upstream version tags and package configuration"
        ) from error
    if version.startswith("0."):
        raise RuntimeError("no reachable version tag found; fetch the upstream tags")

    return version.split("+", 1)[0]


def main() -> int:
    """Print the version or report why it could not be resolved."""
    try:
        version = resolve_docs_version()
    except RuntimeError as error:
        print(f"Unable to resolve docs version: {error}", file=sys.stderr)
        return 1

    print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main())
