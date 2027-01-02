"""Pin the fork's CI coverage and execute its required check."""

import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from graphlib import TopologicalSorter
from itertools import product
from pathlib import Path
from typing import Any

import pytest
import yaml

CI = Path(__file__).resolve().parents[2] / ".github/workflows/ci.yml"
FULL_EVENTS = ("schedule", "workflow_dispatch", "merge_group")
LINUX = "ubuntu-26.04"
MACOS = "macos-26"
WINDOWS = "windows-2025"

# What: a conditional JSON matrix. Why: both event branches need checking.
# Example: fromJSON( github.event_name == 'pull_request' && '[1]' || '[2]' ).
OS_BY_EVENT = re.compile(
    r"""\$\{\{ \s* fromJSON\( \s* github\.event_name \s* == \s*
        'pull_request' \s* && \s* '([^']+)' \s* \|\| \s*
        '([^']+)' \s* \) \s* \}\}""",
    re.VERBOSE,
)


@dataclass(frozen=True)
class _Leg:
    runner: str
    split: int | None = None
    baseline: str | None = None


def _shards(*runners: str, count: int = 3) -> Counter[_Leg]:
    """List the expected shard legs for each runner."""
    return Counter(
        _Leg(runner, split) for runner in runners for split in range(1, count + 1)
    )


PR_LEGS = {
    "tests": _shards(LINUX, count=6),
    "test-collection": Counter([_Leg(LINUX)]),
    "lint-baseline": Counter([_Leg(LINUX)]),
    "site-build": Counter([_Leg(LINUX)]),
    "site-build-validation": Counter([_Leg(LINUX)]),
    "site-tests": _shards(LINUX),
    "rust-checks": Counter([_Leg(LINUX)]),
    "pathspec-1x": Counter([_Leg(LINUX)]),
    "watchman-runtime-validation": Counter([_Leg(LINUX)]),
    "pr-checks": Counter([_Leg(LINUX)]),
}
FULL_LEGS = {
    **PR_LEGS,
    "changes": Counter([_Leg(LINUX)]),
    "tests-macos": _shards(MACOS, WINDOWS),
    "rust-checks": Counter([_Leg(LINUX), _Leg(WINDOWS)]),
    "watchman-runtime-validation": Counter([_Leg(LINUX), _Leg(WINDOWS)]),
    "native-wheel-smoke-arm64": Counter([_Leg("ubuntu-24.04-arm")]),
    "old-linux-wheel-smoke": Counter(
        [
            _Leg(LINUX, baseline="UBUNTU_20_04_IMAGE"),
            _Leg(LINUX, baseline="UBUNTU_22_04_IMAGE"),
        ]
    ),
    "native-dev-macos": Counter([_Leg(MACOS)]),
    "watchman-rollout-gate": Counter([_Leg(LINUX)]),
}
PR_NEEDS = sorted(PR_LEGS.keys() - {"pr-checks"})


@pytest.fixture(scope="module")
def jobs() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = yaml.safe_load(CI.read_text(encoding="utf-8"))[
        "jobs"
    ]
    return loaded


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _job_runs(
    job: dict[str, Any], event: str, successful: set[str], *, cancelled: bool
) -> bool:
    """Evaluate the known job guards against the run and dependency status."""
    condition = job.get("if", "success()")
    match condition:
        case "always()":
            return True
        case "success()":
            allowed = True
        case "github.event_name != 'pull_request'":
            allowed = event != "pull_request"
        case (
            "${{ !cancelled() && (github.event_name != 'pull_request' "
            "|| needs.changes.outputs.macos == 'true') }}"
        ):
            # A skipped detector has no output; assume a sensitive change on success.
            return not cancelled and (
                event != "pull_request" or "changes" in successful
            )
        case (
            "github.event_name != 'pull_request' || "
            "needs.changes.outputs.macos == 'true'"
        ):
            # The upstream form falls through to the implicit success check.
            allowed = event != "pull_request" or "changes" in successful
        case (
            "github.repository == 'chunkhound/chunkhound' "
            "&& github.event_name == 'push' && github.ref == 'refs/heads/main'"
        ):
            # Even in upstream's main branch context, a push is required.
            allowed = event == "push"
        case "needs.alpha-current-main.outputs.publish == 'true'":
            # Assume the snapshot is still current if the check ever runs.
            allowed = "alpha-current-main" in successful
        case _:
            raise AssertionError(f"Unsupported job condition: {condition!r}")

    return not cancelled and allowed and successful.issuperset(_needs(job))


def _axis(values: Any, event: str) -> list[Any]:
    """Resolve a literal axis or an event-dependent choice of runner lists."""
    if isinstance(values, str) and (match := OS_BY_EVENT.fullmatch(values)):
        values = json.loads(match[1 if event == "pull_request" else 2])
    assert isinstance(values, list) and values, f"Unsupported matrix axis: {values!r}"
    return values


def expand_ci_matrix(job: dict[str, Any], event: str) -> list[dict[str, Any]]:
    """Expand matrix rows without folding standalone additions into later ones."""
    matrix = job.get("strategy", {}).get("matrix")
    if matrix is None:
        return [{}]
    assert "exclude" not in matrix, "Matrix excludes are not modeled"
    includes = matrix.get("include", [])
    axes = {
        key: _axis(values, event) for key, values in matrix.items() if key != "include"
    }
    if not axes:
        return list(includes)

    originals = [
        dict(zip(axes, values, strict=True)) for values in product(*axes.values())
    ]
    rows = [row.copy() for row in originals]
    added = []
    for entry in includes:
        matches = [
            row
            for original, row in zip(originals, rows, strict=True)
            if all(
                original[key] == value
                for key, value in entry.items()
                if key in original
            )
        ]
        if not matches:
            added.append(entry)
        for row in matches:
            row.update(entry)
    return rows + added


def _leg(runner: str, row: dict[str, Any]) -> _Leg:
    """Identify the runner and any shard or container variant it executes."""
    if runner == "${{ matrix.os }}":
        runner = row["os"]
    assert isinstance(runner, str) and "${{" not in runner, runner
    return _Leg(runner, row.get("split"), row.get("image_var"))


def _expanded_jobs(
    jobs: dict[str, dict[str, Any]],
    event: str,
    *,
    failed_job: str | None = None,
    cancelled: bool = False,
) -> dict[str, Counter[_Leg]]:
    """Resolve job guards before expanding matrices, in dependency order."""
    expanded = {}
    successful = set()
    graph = TopologicalSorter({name: _needs(job) for name, job in jobs.items()})
    for name in graph.static_order():
        job = jobs[name]
        if _job_runs(job, event, successful, cancelled=cancelled):
            expanded[name] = Counter(
                _leg(job["runs-on"], row) for row in expand_ci_matrix(job, event)
            )
            if name != failed_job:
                successful.add(name)
    return expanded


def test_pull_request_runs_only_the_expected_linux_legs(
    jobs: dict[str, dict[str, Any]],
) -> None:
    assert _expanded_jobs(jobs, "pull_request") == PR_LEGS


@pytest.mark.parametrize("event", FULL_EVENTS)
def test_full_run_keeps_every_non_alpha_leg(
    jobs: dict[str, dict[str, Any]], event: str
) -> None:
    expanded = _expanded_jobs(jobs, event)
    assert expanded == FULL_LEGS
    assert jobs.keys() - expanded.keys() == {"alpha-current-main", "release-alpha"}


@pytest.mark.parametrize("event", FULL_EVENTS)
def test_full_run_keeps_macos_and_windows_shards_when_changes_fails(
    jobs: dict[str, dict[str, Any]], event: str
) -> None:
    expanded = _expanded_jobs(jobs, event, failed_job="changes")
    assert expanded.get("tests-macos") == FULL_LEGS["tests-macos"]


@pytest.mark.parametrize("event", ("pull_request", *FULL_EVENTS))
def test_cancelled_workflow_does_not_run_macos_or_windows_shards(
    jobs: dict[str, dict[str, Any]], event: str
) -> None:
    assert "tests-macos" not in _expanded_jobs(jobs, event, cancelled=True)


def test_pr_checks_always_runs_and_needs_every_pull_request_job(
    jobs: dict[str, dict[str, Any]],
) -> None:
    gate = jobs["pr-checks"]
    assert gate["if"] == "always()"
    assert gate["timeout-minutes"] == 5
    pr_jobs = _expanded_jobs(jobs, "pull_request")
    assert set(_needs(gate)) == pr_jobs.keys() - {"pr-checks"}


def _bash() -> str:
    """Find Git Bash explicitly to avoid the Windows WSL launcher stub."""
    if os.name != "nt":
        return "bash"
    git = shutil.which("git")
    assert git is not None, "Git for Windows is required to run the gate"
    git_dir = Path(git).resolve().parent
    for directory in (git_dir, git_dir.parent / "bin", git_dir.parent / "usr" / "bin"):
        bash = directory / "bash.exe"
        if bash.is_file():
            return str(bash)
    raise AssertionError("Git Bash is required to run the gate")


@pytest.fixture(scope="module")
def gate_bash() -> list[str]:
    """Use the same Bash environment to find the required tool and run the gate."""
    command = [_bash(), "--noprofile", "--norc", "-c"]
    probe = subprocess.run(
        [*command, "command -v jq"], capture_output=True, check=False, timeout=10
    )
    linux_ci = sys.platform == "linux" and bool(os.environ.get("CI"))
    if probe.returncode == 1 and not linux_ci:
        pytest.skip("jq not found in Bash")
    assert probe.returncode == 0, "Bash could not resolve jq"
    return command


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({}, id="all-success"),
        pytest.param(None, id="empty"),
        pytest.param({"tests": "failure", "site-tests": "cancelled"}, id="multiple"),
        *(
            pytest.param({name: result}, id=f"{name}-{result}")
            for name in PR_NEEDS
            for result in ("failure", "cancelled", "skipped")
        ),
    ],
)
def test_pr_checks_script_fails_closed(
    jobs: dict[str, dict[str, Any]],
    gate_bash: list[str],
    overrides: dict[str, str] | None,
) -> None:
    step = jobs["pr-checks"]["steps"][0]
    [(env_key, expression)] = step["env"].items()
    assert expression == "${{ toJSON(needs) }}"
    needs = {}
    if overrides is not None:
        needs = {
            name: {"result": overrides.get(name, "success"), "outputs": {}}
            for name in PR_NEEDS
        }

    completed = subprocess.run(
        [*gate_bash, step["run"]],
        env={**os.environ, env_key: json.dumps(needs)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    errors = [
        line for line in completed.stdout.splitlines() if line.startswith("::error::")
    ]
    assert completed.returncode == (0 if overrides == {} else 1), completed.stderr
    if overrides is None:
        assert errors
    else:
        assert sorted(errors) == sorted(
            f"::error::{name}: {result}" for name, result in overrides.items()
        )
