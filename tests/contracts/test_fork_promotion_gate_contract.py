"""Pin the full CI requirement for stable fork promotion."""

import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

PROMOTION = Path(__file__).resolve().parents[2] / ".github/workflows/fork-promote.yml"
GATE = "Require green full CI run"
REPOSITORY = "test-owner/test-fork"
COMMIT = "d76e2bd2664dfde79195c1437a54be53e02f7360"
OTHER_COMMIT = "31f25c38b0fa87643500d5d01535b2f5909b6dc0"
RUNS_URL = f"https://github.com/{REPOSITORY}/actions/runs"
RELEASE_MUTATION = re.compile(
    r"\bgh\s+release\s+(?:create|edit|upload|delete)\b"
    r"|\bgh\s+api\b[^\n]*(?:--method[ =]|-X\s+)(?:DELETE|PATCH|POST|PUT)\b"
    r"[^\n]*/releases\b"
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="promotion runs on Ubuntu")


@dataclass(frozen=True)
class _Run:
    event: str
    status: str = "completed"
    conclusion: str | None = "success"
    head_sha: str = COMMIT
    html_url: str = f"{RUNS_URL}/101"


@pytest.fixture(scope="module")
def promote() -> dict[str, Any]:
    """Load the promotion job from the workflow under test."""
    workflow = yaml.safe_load(PROMOTION.read_text(encoding="utf-8"))
    return workflow["jobs"]["promote"]


@pytest.fixture(scope="module")
def gate_bash() -> list[str]:
    """Find jq in the same Bash environment used to execute the workflow step."""
    command = ["bash", "--noprofile", "--norc", "-c"]
    probe = subprocess.run(
        [*command, "command -v jq"], capture_output=True, check=False, timeout=10
    )
    linux_ci = sys.platform == "linux" and bool(os.environ.get("CI"))
    if probe.returncode == 1 and not linux_ci:
        pytest.skip("jq not found in Bash")
    assert probe.returncode == 0, "Bash could not resolve jq"
    return command


def _run_gate(
    promote: dict[str, Any],
    gate_bash: list[str],
    tmp_path: Path,
    response: str,
    error: str = "",
) -> subprocess.CompletedProcess[str]:
    """Execute the workflow step with a local stand-in for the GitHub API."""
    [script] = [step["run"] for step in promote["steps"] if step.get("name") == GATE]
    gh = tmp_path / "gh"
    gh.write_text(
        """#!/bin/bash
if [[ "$#" -ne 3 || "$1" != api || "$2" != --paginate || "$3" != "$GH_ENDPOINT" ]]; then
  printf 'Unexpected gh invocation\\n' >&2
  exit 2
fi
printf '%s\\n' "$GH_RESPONSE"
if [[ -n "$GH_ERROR" ]]; then
  printf '%s\\n' "$GH_ERROR" >&2
  exit 1
fi
""",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    return subprocess.run(
        [*gate_bash, script],
        env={
            **os.environ,
            "PATH": os.pathsep.join((str(tmp_path), os.environ["PATH"])),
            "GH_REPO": REPOSITORY,
            "EXPECTED_COMMIT": COMMIT,
            "GH_ENDPOINT": (
                f"repos/{REPOSITORY}/actions/workflows/ci.yml/runs"
                f"?head_sha={COMMIT}&per_page=100"
            ),
            "GH_RESPONSE": response,
            "GH_ERROR": error,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _run_response(runs: list[_Run]) -> str:
    """Encode a page of workflow runs in the GitHub API format."""
    return json.dumps(
        {"total_count": len(runs), "workflow_runs": [asdict(run) for run in runs]}
    )


@pytest.mark.parametrize(
    "runs",
    [
        *(
            pytest.param([_Run(event)], id=event)
            for event in ("schedule", "workflow_dispatch", "merge_group", "push")
        ),
        pytest.param(
            [
                _Run("workflow_dispatch", html_url=f"{RUNS_URL}/102"),
                _Run("schedule", conclusion="failure"),
            ],
            id="green-after-failure",
        ),
        pytest.param(
            [
                _Run("schedule", conclusion="failure", html_url=f"{RUNS_URL}/102"),
                _Run("workflow_dispatch"),
            ],
            id="green-before-failure",
        ),
    ],
)
def test_accepts_green_full_run(
    promote: dict[str, Any], gate_bash: list[str], tmp_path: Path, runs: list[_Run]
) -> None:
    result = _run_gate(promote, gate_bash, tmp_path, _run_response(runs))
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "runs",
    [
        pytest.param([], id="no-runs"),
        *(
            pytest.param([_Run("schedule", conclusion=conclusion)], id=conclusion)
            for conclusion in ("failure", "cancelled")
        ),
        *(
            pytest.param([_Run("schedule", status=status, conclusion=None)], id=status)
            for status in ("queued", "in_progress")
        ),
        pytest.param([_Run("pull_request")], id="pull-request-only"),
        pytest.param(
            [
                _Run("pull_request", html_url=f"{RUNS_URL}/102"),
                _Run("schedule", conclusion="failure"),
            ],
            id="pull-request-and-failed-full-run",
        ),
        pytest.param([_Run("schedule", head_sha=OTHER_COMMIT)], id="different-commit"),
    ],
)
def test_rejects_without_green_full_run(
    promote: dict[str, Any], gate_bash: list[str], tmp_path: Path, runs: list[_Run]
) -> None:
    result = _run_gate(promote, gate_bash, tmp_path, _run_response(runs))
    assert result.returncode == 1, result.stderr
    assert COMMIT in result.stderr
    assert f"gh workflow run ci.yml -R {REPOSITORY} --ref fork-latest" in result.stderr
    assert "promote again once that run is green" in result.stderr.lower()
    for run in runs:
        if run.head_sha != COMMIT:
            continue
        conclusion = run.conclusion if run.conclusion is not None else "null"
        assert f"{run.event} {run.status} {conclusion} {run.html_url}" in result.stderr


def test_api_failure_stops_promotion(
    promote: dict[str, Any], gate_bash: list[str], tmp_path: Path
) -> None:
    error = "gh: Not Found (HTTP 404)"
    result = _run_gate(promote, gate_bash, tmp_path, '{"message":"Not Found"}', error)
    assert result.returncode == 1, result.stderr
    assert error in result.stderr
    assert "gh workflow run" not in result.stderr
    assert "jq:" not in result.stderr


def test_gate_is_before_release_mutations_with_required_permissions(
    promote: dict[str, Any],
) -> None:
    steps = promote["steps"]
    names = [step.get("name") for step in steps]
    gate = names.index(GATE)
    assert names.index("Verify assets and source commit") < gate
    mutations = [
        index
        for index, step in enumerate(steps)
        if RELEASE_MUTATION.search(step.get("run", ""))
    ]
    assert mutations and gate < min(mutations)
    assert promote["permissions"]["actions"] == "read"
    assert promote["permissions"]["contents"] == "write"
