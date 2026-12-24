"""Exercise the CI retry runner and its downstream gates as subprocesses."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
RUNNER = "run_ci_attempt.py"
KEEP_FAILURE = "--keep-completed-failure"


def _invoke(
    tmp_path: Path, script: str, *args: str
) -> subprocess.CompletedProcess[str]:
    """Run a CI script against an isolated test project."""
    return subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": ""},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def _run_attempt(
    tmp_path: Path, *options: str, results: str = "results.xml"
) -> subprocess.CompletedProcess[str]:
    """Record an attempt against the sample test."""
    return _invoke(
        tmp_path,
        RUNNER,
        "run",
        "--evidence",
        "evidence",
        "--results",
        results,
        *options,
        "--",
        "test_sample.py",
    )


@pytest.fixture
def sample(tmp_path: Path) -> Path:
    """Create a test that records each execution before failing."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_sample.py").write_text(
        "from pathlib import Path\n"
        "def test_sample():  # flaky: deliberate contract fixture\n"
        "    with Path('executions').open('a') as log:\n"
        "        log.write('ran\\n')\n"
        "    assert False\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "unannotated"])
def test_completed_failure_is_kept_for_both_gates(
    sample: Path, annotated: bool
) -> None:
    if not annotated:
        test_file = sample / "test_sample.py"
        source = test_file.read_text(encoding="utf-8")
        test_file.write_text(
            source.replace("  # flaky: deliberate contract fixture", ""),
            encoding="utf-8",
        )

    first = _run_attempt(sample, KEEP_FAILURE)
    assert first.returncode == 1, first.stdout + first.stderr
    evidence = sample / "evidence"
    marker = evidence / "latest-attempt"
    assert marker.read_text(encoding="utf-8") == "attempt-1\n"
    original_marker = marker.read_bytes()
    results = sample / "results.xml"
    original_results = results.read_bytes()
    assert original_results == (evidence / "attempt-1/test-results.xml").read_bytes()

    second = _run_attempt(sample, KEEP_FAILURE)
    assert second.returncode == 1, second.stdout + second.stderr
    [notice] = (second.stdout + second.stderr).splitlines()
    assert "Skipping pytest retry" in notice and "attempt-1" in notice
    assert (sample / "executions").read_text(encoding="utf-8").splitlines() == ["ran"]
    assert {path.name for path in evidence.glob("attempt-*")} == {"attempt-1"}
    assert marker.read_bytes() == original_marker
    assert results.read_bytes() == original_results

    required = _invoke(sample, RUNNER, "require", "--evidence", "evidence")
    assert required.returncode == 0, required.stderr
    flaky = _invoke(sample, "check_flaky_annotations.py", "results.xml")
    if annotated:
        assert flaky.returncode == 0, flaky.stderr
        assert "All 1 failing test(s)" in flaky.stdout
    else:
        assert flaky.returncode == 1, flaky.stdout + flaky.stderr
        assert "::test_sample" in flaky.stderr


@pytest.mark.parametrize(
    ("finished", "status", "junit"),
    [
        pytest.param(False, None, None, id="timeout"),
        pytest.param(False, "1", "<testsuites/>", id="no-finished-marker"),
        pytest.param(True, "-9", "<testsuites/>", id="killed-pytest"),
        pytest.param(True, "2", "<testsuites/>", id="interrupted"),
        pytest.param(True, "1", None, id="missing-junit"),
        pytest.param(True, "1", "", id="empty-junit"),
    ],
)
def test_opt_in_retries_without_a_completed_failure(
    sample: Path, finished: bool, status: str | None, junit: str | None
) -> None:
    evidence = sample / "evidence"
    prior = evidence / "attempt-1"
    prior.mkdir(parents=True)
    (evidence / "latest-attempt").write_text("attempt-1\n", encoding="utf-8")
    if finished:
        (prior / "finished").touch()
    if status is not None:
        (prior / "exit").write_text(status, encoding="utf-8")
    if junit is not None:
        (prior / "test-results.xml").write_text(junit, encoding="utf-8")

    retry = _run_attempt(sample, KEEP_FAILURE)
    assert retry.returncode == 1, retry.stdout + retry.stderr
    assert (sample / "executions").read_text(encoding="utf-8").splitlines() == ["ran"]
    assert (evidence / "latest-attempt").read_text(encoding="utf-8") == "attempt-2\n"
    required = _invoke(sample, RUNNER, "require", "--evidence", "evidence")
    assert required.returncode == 0, required.stderr


def test_completed_failure_is_retried_without_opt_in(sample: Path) -> None:
    for _ in range(2):
        attempt = _run_attempt(sample)
        assert attempt.returncode == 1, attempt.stdout + attempt.stderr
    executions = (sample / "executions").read_text(encoding="utf-8").splitlines()
    assert executions == ["ran", "ran"]
    required = _invoke(sample, RUNNER, "require", "--evidence", "evidence")
    assert required.returncode == 0, required.stderr


def test_failed_result_publication_leaves_attempt_unfinished(sample: Path) -> None:
    attempt = _run_attempt(sample, results="missing-parent/results.xml")
    assert attempt.returncode != 0, attempt.stdout + attempt.stderr
    directory = sample / "evidence/attempt-1"
    assert (directory / "test-results.xml").stat().st_size > 0
    assert not (directory / "exit").exists()
    assert not (directory / "finished").exists()
    required = _invoke(sample, RUNNER, "require", "--evidence", "evidence")
    assert required.returncode == 1
    assert "did not finish" in required.stderr


def test_missing_junit_is_reported_as_a_finished_attempt(sample: Path) -> None:
    (sample / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def pytest_unconfigure(config):\n"
        "    Path(config.option.xmlpath).unlink()\n",
        encoding="utf-8",
    )
    attempt = _run_attempt(sample)
    assert attempt.returncode == 1, attempt.stdout + attempt.stderr
    assert (sample / "evidence/attempt-1/finished").is_file()
    assert not (sample / "results.xml").exists()
    required = _invoke(sample, RUNNER, "require", "--evidence", "evidence")
    assert required.returncode == 1
    assert "produced no junit results" in required.stderr
