"""Exercise the fork's lint gate through its actual CI entry point."""

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = "scripts/fork_lint_baseline.py"
RUFF_LIST = "scripts/fork_baseline_ruff.txt"
MYPY_LIST = "scripts/fork_baseline_mypy.txt"
LONG_FILE = "chunkhound/long_line.py"
TYPE_FILE = "chunkhound/typing_errors.py"
VERSION_FILE = "chunkhound/_version.py"
LONG_TEXT = "long string content " * 6
LONG_LINE = f'VALUE = "{LONG_TEXT}"\n'
UNTYPED = "def existing():\n    return 1\n"
WRONG_TYPE = 'number: int = "wrong"\n'
UPSTREAM_URL = "https://github.com/chunkhound/chunkhound.git"
UV_PYTHON = ("uv", "run", "--no-sync", "python")

pytestmark = pytest.mark.skipif(os.name == "nt", reason="lint-baseline runs on Ubuntu")


def _put(repo: Path, path: str, text: str) -> None:
    destination = repo / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding="utf-8")


def _run(
    repo: Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Use the test environment's installed tools without syncing a scratch repo."""
    return subprocess.run(
        args,
        cwd=repo,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "UV_PROJECT_ENVIRONMENT": sys.prefix,
            **(env or {}),
        },
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=120,
    )


def _expect(
    result: subprocess.CompletedProcess[str], code: int, *messages: str
) -> str:
    """Assert the command's status and the diagnostics visible to a user."""
    output = result.stdout + result.stderr
    assert result.returncode == code, output
    for message in messages:
        assert message in output, output
    return output


def _git(repo: Path, *args: str) -> str:
    result = _run(repo, "git", *args)
    _expect(result, 0)
    return result.stdout.strip()


def _commit(repo: Path) -> str:
    """Record all fixture changes as a candidate tree for CI."""
    _git(repo, "add", "--all")
    _git(repo, "commit", "--allow-empty", "-qm", "Fixture change")
    return _git(repo, "rev-parse", "HEAD")


def _merge_checkout(repo: Path, base: str, tip: str) -> None:
    """Build a merge commit with the candidate tree and CI's parent order."""
    merge = _git(
        repo, "commit-tree", f"{tip}^{{tree}}", "-p", base, "-p", tip, "-m", "Test merge"
    )
    _git(repo, "checkout", "--detach", merge)


def _update(repo: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return _run(repo, *UV_PYTHON, SCRIPT, "update", *args, env=env)


@pytest.fixture(scope="module")
def prepared_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create and baseline one reproducible set of existing diagnostics."""
    repo = tmp_path_factory.mktemp("lint-baseline")
    (repo / "scripts").mkdir()
    for path in (SCRIPT, "pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / path, repo / path)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "CI Contract")
    _git(repo, "config", "user.email", "ci-contract@example.test")
    _git(repo, "config", "core.hooksPath", os.devnull)
    _put(repo, ".gitignore", ".mypy_cache/\n.ruff_cache/\n")
    for path in ("chunkhound/__init__.py", "brand/.keep", "tests/debug/.keep"):
        _put(repo, path, "")
    _put(repo, VERSION_FILE, '__version__ = "0.0.0"\n')
    _put(repo, LONG_FILE, LONG_LINE)
    _put(repo, TYPE_FILE, UNTYPED)
    _git(repo, "branch", "without-lists", _commit(repo))
    _expect(_update(repo), 0)
    assert (repo / RUFF_LIST).read_text(encoding="utf-8") == (
        f"{LONG_FILE}: E501 | {LONG_LINE.strip()}\n"
    )
    mypy_entries = (repo / MYPY_LIST).read_text(encoding="utf-8").split("\n")
    assert len(mypy_entries) == 2 and mypy_entries[0].startswith(f"{TYPE_FILE}:0:")
    _commit(repo)
    return repo


@pytest.fixture
def repo(prepared_repo: Path, tmp_path: Path) -> Path:
    """Give each case a fresh copy of the prepared history and baselines."""
    return shutil.copytree(prepared_repo, tmp_path / "fork")


@dataclass(frozen=True)
class _Gate:
    command: str
    base_key: str

    def run(
        self, repo: Path, event: str, base: str = "", **env: str
    ) -> subprocess.CompletedProcess[str]:
        """Run the workflow step in Bash with its Actions context populated."""
        return _run(
            repo,
            "bash",
            "--noprofile",
            "--norc",
            "-eo",
            "pipefail",
            "-c",
            self.command,
            env={**env, "GITHUB_EVENT_NAME": event, self.base_key: base},
        )


@pytest.fixture(scope="module")
def gate() -> _Gate:
    """Load the checked-in command and resolve its merge-queue input."""
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text("utf-8"))
    [step] = [step for step in workflow["jobs"]["lint-baseline"]["steps"] if "run" in step]
    [(key, expression)] = step["env"].items()
    assert expression == "${{ github.event.merge_group.base_sha }}"
    return _Gate(step["run"], key)


@pytest.mark.parametrize(
    ("case", "changes", "expected"),
    [
        ("unchanged", {}, ()),
        (
            "new-ruff",
            {"chunkhound/unused.py": "import os\n"},
            ("New error: chunkhound/unused.py:1: F401",),
        ),
        (
            "new-mypy",
            {TYPE_FILE: WRONG_TYPE + "\n\n" + UNTYPED},
            (f"New error: {TYPE_FILE}:1: error: Incompatible types",),
        ),
        (
            "shifted",
            {LONG_FILE: "# Shift\n" + LONG_LINE, TYPE_FILE: "# Shift\n" + UNTYPED},
            (),
        ),
        (
            "duplicate-ruff",
            {LONG_FILE: LONG_LINE * 2},
            (f"New error: {LONG_FILE}:2: E501",),
        ),
        (
            "duplicate-mypy",
            {TYPE_FILE: UNTYPED + "\n\n" + UNTYPED.replace("existing", "other")},
            (f"New error: {TYPE_FILE}:5: error: Function is missing a return type",),
        ),
        (
            "fixed",
            {LONG_FILE: 'VALUE = "short"\n', TYPE_FILE: ""},
            (
                f"Obsolete baseline entry: {LONG_FILE}: E501 | {LONG_LINE.strip()}",
                f"Obsolete baseline entry: {TYPE_FILE}:0: error:",
                f"{SCRIPT} update",
            ),
        ),
        (
            "equal-length",
            {LONG_FILE: LONG_LINE.replace("long", "wide")},
            (f"New error: {LONG_FILE}:1: E501", f"Obsolete baseline entry: {LONG_FILE}"),
        ),
        (
            "format",
            {
                "chunkhound/unformatted.py": "value=1\n",
                "chunkhound/unused.py": "import os\n",
                TYPE_FILE: WRONG_TYPE,
            },
            (
                "ruff format --check: exit 1",
                "Would reformat: chunkhound/unformatted.py",
                "New error: chunkhound/unused.py:1: F401",
                f"New error: {TYPE_FILE}:1: error: Incompatible types",
            ),
        ),
    ],
)
def test_pull_request_diagnostics(
    repo: Path, gate: _Gate, case: str, changes: dict[str, str], expected: tuple[str, ...]
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    for path, text in changes.items():
        _put(repo, path, text)
    _merge_checkout(repo, base, _commit(repo))
    output = _expect(gate.run(repo, "pull_request"), int(bool(expected)), *expected)
    if case.startswith("duplicate-"):
        assert output.count("New error: ") == 1, output


@pytest.mark.parametrize("setting", ("fix", "fix-only"))
def test_pull_request_ruff_does_not_apply_configured_fixes(
    repo: Path, gate: _Gate, setting: str
) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    config = (repo / "pyproject.toml").read_text(encoding="utf-8")
    config = config.replace("[tool.ruff]\n", f"[tool.ruff]\n{setting} = true\n")
    _put(repo, "pyproject.toml", config)
    unused = "chunkhound/unused.py"
    _put(repo, unused, "import os\n")
    _merge_checkout(repo, base, _commit(repo))
    _expect(gate.run(repo, "pull_request"), 1, f"New error: {unused}:1: F401")
    assert (repo / unused).read_text(encoding="utf-8") == "import os\n"


def test_mypy_names_new_error_beside_listed_unicode_separator(
    repo: Path, gate: _Gate
) -> None:
    _put(
        repo,
        "chunkhound/payload.py",
        "from typing import TypedDict\n\n\n"
        "class Payload(TypedDict):\n"
        "    value: int\n\n\n"
        'payload: Payload = {"value": 1}\n'
        'payload["\\u2028"]\n',
    )
    baseline = repo / MYPY_LIST
    baseline.unlink()
    _expect(_update(repo), 0)
    before = baseline.read_bytes()
    assert 'has no key "\u2028"'.encode("utf-8") in before
    _put(repo, TYPE_FILE, WRONG_TYPE + "\n\n" + UNTYPED)
    message = f"New error: {TYPE_FILE}:1: error: Incompatible types"
    _expect(gate.run(repo, "schedule"), 1, message)
    _expect(_update(repo), 1, message)
    assert baseline.read_bytes() == before


def _upstream(repo: Path) -> Path:
    """Model upstream with a separate repository on the shared original commit."""
    upstream = shutil.copytree(repo, repo.with_name("upstream"))
    _git(upstream, "reset", "--hard", "without-lists")
    return upstream


def _redirect(upstream: Path) -> dict[str, str]:
    """Keep the workflow's public fetch local, failing closed on other remotes."""
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{upstream.as_uri()}.insteadOf",
        "GIT_CONFIG_VALUE_0": UPSTREAM_URL,
        "GIT_ALLOW_PROTOCOL": "file",
    }


@pytest.mark.parametrize(
    ("event", "case", "success"),
    [
        ("pull_request", "same-size-growth", False),
        ("pull_request", "named-sync-branch", False),
        ("pull_request", "upstream-sync", True),
        ("pull_request", "first-baselines", True),
        ("merge_group", "mypy-growth", False),
        ("merge_group", "unchanged", True),
    ],
)
def test_baseline_growth(
    repo: Path, gate: _Gate, event: str, case: str, success: bool
) -> None:
    upstream = _upstream(repo)
    base_ref = "without-lists" if case == "first-baselines" else "HEAD"
    base = _git(repo, "rev-parse", base_ref)
    env = _redirect(upstream)
    if case == "named-sync-branch":
        _git(repo, "switch", "-c", "sync/upstream")
        env["GITHUB_HEAD_REF"] = "sync/upstream"
    if case == "mypy-growth":
        _put(repo, TYPE_FILE, WRONG_TYPE + "\n\n" + UNTYPED)
        (repo / MYPY_LIST).unlink()
        _expect(_update(repo), 0)
    elif case != "unchanged":
        text = LONG_LINE * 2
        if case == "same-size-growth":
            text = LONG_LINE.replace("long", "wide")
        _put(repo, LONG_FILE, text)
        (repo / RUFF_LIST).unlink()
        _expect(_update(repo), 0)
    tip = _commit(repo)
    if case == "upstream-sync":
        _put(upstream, LONG_FILE, LONG_LINE * 2)
        upstream_commit = _commit(upstream)
        _git(repo, "fetch", upstream.as_uri(), "refs/heads/main")
        _merge_checkout(repo, upstream_commit, tip)
        tip = _git(repo, "rev-parse", "HEAD")
    _merge_checkout(repo, base, tip)
    if case == "named-sync-branch":
        # The simulated Actions checkout still points at the tested merge commit.
        _git(repo, "branch", "-f", "sync/upstream", "HEAD")
        _git(repo, "switch", "sync/upstream")
    merge_group_base = base if event == "merge_group" else ""
    output = _expect(gate.run(repo, event, merge_group_base, **env), int(not success))
    if not success:
        assert "Baseline growth without new upstream commits" in output, output
        added_at = TYPE_FILE if case == "mypy-growth" else LONG_FILE
        assert f"Added baseline entry: {added_at}:" in output, output
    if case == "upstream-sync":
        assert "Baseline growth allowed" in output, output
        assert f"Added baseline entry: {LONG_FILE}: E501" in output, output


@pytest.mark.parametrize("event", ("schedule", "workflow_dispatch"))
def test_runs_without_a_growth_base(repo: Path, gate: _Gate, event: str) -> None:
    _expect(gate.run(repo, event), 0, f"Skipping baseline growth check for {event}")
    _put(repo, TYPE_FILE, WRONG_TYPE)
    _expect(gate.run(repo, event), 1, f"New error: {TYPE_FILE}:1: error:")


def _crash_shim(tmp_path: Path, tool: str) -> Path:
    """Preserve real tool output but turn a completed diagnostic run into a crash."""
    shim = tmp_path / "shim"
    _put(shim, f"{tool}/__init__.py", "")
    _put(
        shim,
        f"{tool}/__main__.py",
        "import os, subprocess, sys\n"
        "env = os.environ.copy()\n"
        "env.pop('PYTHONPATH', None)\n"
        f"run = subprocess.run([sys.executable, '-m', '{tool}', *sys.argv[1:]], "
        "env=env, check=False, timeout=60)\n"
        f"if {tool!r} == 'mypy' or sys.argv[1] == 'check':\n"
        "    assert run.returncode == 1\n"
        "    print('simulated tool crash', file=sys.stderr)\n"
        "    sys.exit(2)\n"
        "sys.exit(run.returncode)\n",
    )
    return shim


@pytest.mark.parametrize("tool", ("mypy", "ruff"))
def test_known_errors_do_not_mask_crash(
    repo: Path, gate: _Gate, tmp_path: Path, tool: str
) -> None:
    shim = _crash_shim(tmp_path, tool)
    label = "ruff check" if tool == "ruff" else tool
    _expect(
        gate.run(repo, "schedule", PYTHONPATH=str(shim)),
        1,
        f"{label}: exit 2",
        "simulated tool crash",
    )


def test_mypy_rejects_inflated_summary(repo: Path, gate: _Gate, tmp_path: Path) -> None:
    known = (repo / MYPY_LIST).read_text(encoding="utf-8").rstrip("\n")
    raw = known.replace(":0:", ":1:", 1)
    shim = tmp_path / "shim"
    _put(shim, "mypy/__init__.py", "")
    _put(
        shim,
        "mypy/__main__.py",
        f"print({raw!r})\n"
        "print('Found 2 errors in 1 file (checked 5 source files)')\n"
        "raise SystemExit(1)\n",
    )
    _expect(
        gate.run(repo, "schedule", PYTHONPATH=str(shim)),
        1,
        "mypy: exit 1 (summary, raw and normalized counts disagree)",
    )


def test_update_prunes_without_adopting_new_errors(repo: Path) -> None:
    old_ruff = (repo / RUFF_LIST).read_bytes()
    old_mypy = (repo / MYPY_LIST).read_bytes()
    _put(repo, LONG_FILE, 'VALUE = "short"\n')
    _put(repo, "chunkhound/unused.py", "import os\n")
    _put(repo, "chunkhound/unformatted.py", "value=1\n")
    _expect(_update(repo), 1, "ruff format --check: exit 1")
    assert (repo / RUFF_LIST).read_bytes() == old_ruff
    assert (repo / MYPY_LIST).read_bytes() == old_mypy
    (repo / "chunkhound/unformatted.py").unlink()
    _expect(
        _update(repo),
        1,
        f"Removed baseline entry: {LONG_FILE}: E501",
        "New error: chunkhound/unused.py:1: F401",
    )
    assert (repo / RUFF_LIST).read_bytes() == b""
    assert (repo / MYPY_LIST).read_bytes() == old_mypy


def test_update_adopts_only_errors_in_formatted_upstream(repo: Path) -> None:
    upstream = _upstream(repo)
    upstream_ruff = "chunkhound/upstream_ruff.py"
    upstream_mypy = "chunkhound/upstream_mypy.py"
    _put(upstream, upstream_ruff, LONG_LINE.replace(" = ", "="))
    _put(upstream, upstream_mypy, WRONG_TYPE)
    (upstream / "brand/.keep").unlink()
    upstream_commit = _commit(upstream)
    _git(repo, "fetch", upstream.as_uri(), "refs/heads/main")
    _put(repo, upstream_ruff, LONG_LINE)
    _put(repo, upstream_mypy, WRONG_TYPE)
    _put(repo, "chunkhound/fork_ruff.py", LONG_LINE)
    _put(repo, "chunkhound/fork_mypy.py", WRONG_TYPE)
    _merge_checkout(repo, upstream_commit, _commit(repo))
    _expect(
        _update(repo, "--upstream", upstream_commit),
        1,
        f"Added upstream baseline entry: {upstream_ruff}: E501",
        f"Added upstream baseline entry: {upstream_mypy}:0: error:",
        "New error: chunkhound/fork_ruff.py:1: E501",
        "New error: chunkhound/fork_mypy.py:1: error:",
    )
    for path, admitted in ((RUFF_LIST, upstream_ruff), (MYPY_LIST, upstream_mypy)):
        text = (repo / path).read_text(encoding="utf-8")
        assert admitted in text
        assert "chunkhound/fork_" not in text


def test_update_upstream_requires_both_baselines(repo: Path) -> None:
    upstream_commit = _git(repo, "rev-parse", "without-lists")
    old_ruff = (repo / RUFF_LIST).read_bytes()
    (repo / MYPY_LIST).unlink()
    _put(repo, LONG_FILE, 'VALUE = "short"\n')
    _put(repo, TYPE_FILE, WRONG_TYPE + "\n\n" + UNTYPED)
    _expect(
        _update(repo, "--upstream", upstream_commit), 1, f"Missing baseline: {MYPY_LIST}"
    )
    assert not (repo / MYPY_LIST).exists()
    assert (repo / RUFF_LIST).read_bytes() == old_ruff


def test_update_rejects_unmerged_upstream(repo: Path) -> None:
    upstream = _upstream(repo)
    upstream_commit = _commit(upstream)
    _git(repo, "fetch", upstream.as_uri(), "refs/heads/main")
    _expect(_update(repo, "--upstream", upstream_commit), 1, "ancestor of HEAD")


def test_update_crash_preserves_both_lists(repo: Path, tmp_path: Path) -> None:
    before = {path: (repo / path).read_bytes() for path in (RUFF_LIST, MYPY_LIST)}
    _put(repo, LONG_FILE, 'VALUE = "short"\n')
    shim = _crash_shim(tmp_path, "mypy")
    _expect(_update(repo, PYTHONPATH=str(shim)), 1, "mypy: exit 2")
    assert {path: (repo / path).read_bytes() for path in before} == before


@pytest.mark.parametrize(
    ("case", "event", "message"),
    [
        ("unknown-event", "push", "Unknown event: push"),
        ("empty-base", "merge_group", "requires a base SHA"),
        ("missing-base", "merge_group", "Cannot read merge_group base commit"),
        ("one-parent", "pull_request", "requires a merge commit with a second parent"),
        ("missing-list", "schedule", f"Missing baseline: {RUFF_LIST}"),
        (
            "missing-version",
            "schedule",
            f"Missing {VERSION_FILE}; run uv sync --locked",
        ),
        ("syntax", "schedule", "invalid-syntax"),
    ],
)
def test_invalid_inputs_fail_without_traceback(
    repo: Path, gate: _Gate, case: str, event: str, message: str
) -> None:
    if case == "missing-list":
        (repo / RUFF_LIST).unlink()
        (repo / LONG_FILE).unlink()
    elif case == "missing-version":
        (repo / VERSION_FILE).unlink()
    elif case == "syntax":
        _put(repo, "chunkhound/broken.py", "def broken(:\n")
    base = "0" * 40 if case == "missing-base" else ""
    output = _expect(gate.run(repo, event, base), 1, message)
    if case == "syntax":
        assert "chunkhound/broken.py:" in output, output
    assert "Traceback" not in output
