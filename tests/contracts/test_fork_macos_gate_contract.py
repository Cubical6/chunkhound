"""Contract for the fork's fixed macOS required check."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
import yaml  # type: ignore[import-untyped]

CI = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"


def _bash_command() -> list[str]:
    if os.name != "nt":
        return ["bash"]
    # Avoid the Windows System32 WSL launcher, as in the path gate contract.
    layouts = (
        ("git", "cmd", "bash.exe"),
        ("git", "bin", "bash.exe"),
        ("git", "usr", "bin", "bash.exe"),
        ("msys64", "usr", "bin", "bash.exe"),
        ("mingw64", "bin", "bash.exe"),
    )
    git = shutil.which("git")
    candidates = []
    if git is not None:
        executable = Path(git).resolve()
        candidates.extend(
            [
                executable.parent / "bash.exe",
                executable.parent.parent / "bin" / "bash.exe",
                executable.parent.parent / "usr" / "bin" / "bash.exe",
            ]
        )
    found = shutil.which("bash")
    if found is not None:
        candidates.append(Path(found))
    for candidate in candidates:
        parts = tuple(part.lower() for part in candidate.resolve().parts)
        if candidate.is_file() and any(
            parts[-len(layout) :] == layout for layout in layouts
        ):
            return [str(candidate)]
    pytest.skip("no Git Bash on this machine: the gate script needs a POSIX shell")


@pytest.mark.parametrize(
    ("changes_result", "macos", "tests_result", "succeeds"),
    [
        ("success", "true", "success", True),
        ("success", "false", "skipped", True),
        ("success", "true", "failure", False),
        ("success", "true", "cancelled", False),
        ("success", "true", "skipped", False),
        ("failure", "", "skipped", False),
    ],
)
def test_macos_required_check(
    changes_result: str, macos: str, tests_result: str, succeeds: bool
) -> None:
    with CI.open(encoding="utf-8") as handle:
        workflow = cast(dict[str, Any], yaml.safe_load(handle))
    job = workflow["jobs"]["tests-macos-gate"]
    assert job["if"] == "always()"
    assert set(job["needs"]) == {"changes", "tests-macos"}
    step = job["steps"][0]
    completed = subprocess.run(
        [*_bash_command(), "-c", step["run"]],
        env={
            **os.environ,
            "CHANGES_RESULT": changes_result,
            "MACOS": macos,
            "TESTS_RESULT": tests_result,
        },
        capture_output=True,
        text=True,
    )
    assert (completed.returncode == 0) == succeeds
