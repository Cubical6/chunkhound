"""Keep workflow actions and runner images pinned across upstream syncs."""

import json
import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]

# What: an action ending in a full SHA. Why: the suffix must be exact.
# Example: "owner/action@" plus 40 hex digits.
PINNED_ACTION = re.compile(r""".+ @ [0-9a-fA-F]{40} \Z""", re.VERBOSE)
# What: a versioned hosted runner. Why: floating labels must not pass.
# Example: "ubuntu-24.04-arm".
PINNED_RUNNER = re.compile(
    r"""(?:ubuntu|macos|windows) - \d+ (?:\.\d+)? (?:-[a-z0-9]+)*""",
    re.VERBOSE,
)
# What: an OS latest label in a value. Why: labels can occur inside expressions.
# Example: "dist-ubuntu-latest_x64".
LATEST_RUNNER = re.compile(
    r"""(?<![A-Za-z0-9]) (?:ubuntu|macos|windows) -latest (?![A-Za-z0-9])""",
    re.VERBOSE | re.IGNORECASE,
)
# What: a matrix axis reference. Why: only a complete reference is resolvable.
# Example: "${{ matrix.os }}".
MATRIX_REFERENCE = re.compile(
    r"""\$\{\{ \s* matrix\. (?P<axis>[\w-]+) \s* \}\}""", re.VERBOSE
)
# What: the known conditional JSON matrix. Why: both branches need checking.
# Example: a pull-request choice between two quoted JSON lists.
JSON_MATRIX = re.compile(
    r"""\$\{\{ \s* fromJSON\( \s* github\.event_name \s* == \s*
        'pull_request' \s* && \s* '(?P<first>\[[^']*\])' \s* \|\| \s*
        '(?P<second>\[[^']*\])' \s* \) \s* \}\}""",
    re.VERBOSE,
)


def _files(root: Path) -> tuple[list[Path], list[Path]]:
    """Find workflow and action manifests under a repository root."""
    workflows = root / ".github" / "workflows"
    actions = root / ".github" / "actions"
    return (
        sorted(path for ext in ("yml", "yaml") for path in workflows.glob(f"*.{ext}")),
        sorted(
            path for ext in ("yml", "yaml") for path in actions.rglob(f"action.{ext}")
        ),
    )


def _values(value: object) -> list[object]:
    if isinstance(value, dict):
        return [value] + [item for child in value.values() for item in _values(child)]
    if isinstance(value, list):
        return [item for child in value for item in _values(child)]
    return [value]


def _matrix_labels(path: Path, job: dict, runner: str, axis: str) -> list:
    """Resolve the supported matrix forms or reject unknown runner labels."""
    matrix = job.get("strategy", {}).get("matrix", {})
    assert isinstance(matrix, dict), f"{path}: {matrix} (for {runner})"
    labels = matrix.get(axis, [])
    if isinstance(labels, str) and (match := JSON_MATRIX.fullmatch(labels)):
        try:
            first = json.loads(match.group("first"))
            second = json.loads(match.group("second"))
        except json.JSONDecodeError:
            raise AssertionError(f"{path}: {labels}") from None
        assert isinstance(first, list) and isinstance(second, list), f"{path}: {labels}"
        labels = first + second
    assert isinstance(labels, list), f"{path}: {labels} (for {runner})"
    include = matrix.get("include", [])
    assert isinstance(include, list), f"{path}: {include} (for {runner})"
    for entry in include:
        assert isinstance(entry, dict), f"{path}: {entry} (for {runner})"
        assert axis in matrix or axis in entry, f"{path}: {entry} (for {runner})"
        if axis in entry:
            labels = labels + [entry[axis]]
    return labels


def _check_runners(path: Path) -> None:
    """Reject floating or unresolvable runner labels throughout a manifest."""
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for value in _values(document):
        if isinstance(value, str):
            assert not LATEST_RUNNER.search(value), f"{path}: {value}"

    for job in document.get("jobs", {}).values():
        if "runs-on" not in job and "uses" in job:
            continue
        runner = job.get("runs-on")
        labels = runner
        if isinstance(runner, str) and (
            reference := MATRIX_REFERENCE.fullmatch(runner)
        ):
            labels = _matrix_labels(path, job, runner, reference.group("axis"))
        elif isinstance(runner, str):
            labels = [runner]
        assert isinstance(labels, list) and labels, f"{path}: {runner}"
        for label in labels:
            assert isinstance(label, str) and PINNED_RUNNER.fullmatch(label), (
                f"{path}: {label}"
            )


WORKFLOW_FILES, ACTION_FILES = _files(ROOT)


@pytest.mark.parametrize("path", WORKFLOW_FILES + ACTION_FILES, ids=str)
def test_external_actions_are_pinned(path: Path) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for value in _values(document):
        if isinstance(value, dict) and "uses" in value:
            reference = value["uses"]
            if not reference.startswith("./"):
                assert PINNED_ACTION.fullmatch(reference), f"{path}: {reference}"


@pytest.mark.parametrize("path", WORKFLOW_FILES + ACTION_FILES, ids=str)
def test_runner_labels_are_pinned(path: Path) -> None:
    _check_runners(path)


def test_rejects_latest_in_action_manifest(tmp_path: Path) -> None:
    path = tmp_path / "action.yaml"
    path.write_text("runs:\n  steps:\n    - run: echo dist-ubuntu-latest\n")

    with pytest.raises(AssertionError, match="dist-ubuntu-latest"):
        _check_runners(path)


def test_finds_both_manifest_extensions(tmp_path: Path) -> None:
    paths = [
        tmp_path / ".github/workflows/one.yml",
        tmp_path / ".github/workflows/two.yaml",
        tmp_path / ".github/actions/one/action.yml",
        tmp_path / ".github/actions/two/action.yaml",
        tmp_path / ".github/actions/site/build/action.yml",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    workflows, actions = _files(tmp_path)

    assert set(workflows) == set(paths[:2])
    assert set(actions) == set(paths[2:])


FROM_JSON = (
    "${{ fromJSON(github.event_name == 'pull_request' && "
    '\'["ubuntu-26.04"]\' || \'["ubuntu-26.04", "windows-2025"]\') }}'
)
BAD_JSON = FROM_JSON.replace('\'["ubuntu-26.04", "windows-2025"]\'', "inputs.runners")


@pytest.mark.parametrize(
    "job",
    [
        "runs-on: ubuntu-26.04",
        "runs-on: ubuntu-24.04-arm",
        "runs-on: macos-15-intel",
        "runs-on: [ubuntu-26.04, windows-2025]",
        "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n    os: [ubuntu-26.04]",
        "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n    include:\n"
        "      - os: macos-15-intel",
        "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n"
        "    os: [ubuntu-26.04]\n    include: [{arch: arm64}]",
        f"runs-on: ${{{{ matrix.os }}}}\nstrategy:\n  matrix:\n    os: {FROM_JSON}",
        "uses: owner/repo/.github/workflows/build.yml@abc",
        "runs-on: ubuntu-26.04\nsteps:\n  - run: echo fork-latest",
    ],
)
def test_accepts_pinned_workflow(tmp_path: Path, job: str) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text("jobs:\n  build:\n    " + job.replace("\n", "\n    "))

    _check_runners(path)


@pytest.mark.parametrize(
    ("job", "value"),
    [
        ("runs-on: ubuntu-slim", "ubuntu-slim"),
        ("runs-on: windows-latest", "windows-latest"),
        ("runs-on: linux-gpu-latest", "linux-gpu-latest"),
        (
            "runs-on: ubuntu-26.04\nif: "
            'fromJSON(\'["ubuntu-latest", "windows-2025"]\')',
            "ubuntu-latest",
        ),
        ("runs-on: macos-latest-xlarge", "macos-latest-xlarge"),
        ("runs-on: self-hosted", "self-hosted"),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n"
            "    os: [ubuntu-26.04, ubuntu-slim]",
            "ubuntu-slim",
        ),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n"
            "    os: [ubuntu-26.04]\n    include:\n      - os: ubuntu-slim",
            "ubuntu-slim",
        ),
        (
            f"runs-on: ${{{{ matrix.os }}}}\nstrategy:\n  matrix:\n    os: "
            f"{FROM_JSON.replace('windows-2025', 'ubuntu-slim')}",
            "ubuntu-slim",
        ),
        ("runs-on: ubuntu-26.04\nif: contains('ubuntu-latest', 'x')", "ubuntu-latest"),
        (
            "runs-on: ubuntu-26.04\ntimeout-minutes: ${{ 'windows-latest' }}",
            "windows-latest",
        ),
        (
            "runs-on: ubuntu-26.04\nsteps:\n  - with:\n      name: dist-ubuntu-latest",
            "dist-ubuntu-latest",
        ),
        (
            "runs-on: ubuntu-26.04\nsteps:\n  - with:\n"
            "      name: dist-ubuntu-latest_x64",
            "dist-ubuntu-latest_x64",
        ),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n"
            "    include: [{os: ubuntu-26.04}, {arch: arm64}]",
            "arm64",
        ),
        ("runs-on: ${{ inputs.runner }}", "${{ inputs.runner }}"),
        ("runs-on: ${{ matrix.os }}-arm", "${{ matrix.os }}-arm"),
        ("runs-on: ${{ matrix.os }}", "${{ matrix.os }}"),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n    arch: [x64]",
            "${{ matrix.os }}",
        ),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n    os: []",
            "${{ matrix.os }}",
        ),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix: ${{ inputs.matrix }}",
            "${{ inputs.matrix }}",
        ),
        (
            "runs-on: ${{ matrix.os }}\nstrategy:\n  matrix:\n"
            "    os: [ubuntu-26.04]\n    include: ${{ inputs.include }}",
            "${{ inputs.include }}",
        ),
        (
            f"runs-on: ${{{{ matrix.os }}}}\nstrategy:\n  matrix:\n    os: {BAD_JSON}",
            "inputs.runners",
        ),
        ("runs-on:\n  group: hosted", "group"),
        ("name: missing runner", "None"),
    ],
)
def test_rejects_unpinned_workflow(tmp_path: Path, job: str, value: str) -> None:
    path = tmp_path / "workflow.yaml"
    path.write_text("jobs:\n  build:\n    " + job.replace("\n", "\n    "))

    with pytest.raises(AssertionError) as failure:
        _check_runners(path)

    assert str(path) in str(failure.value)
    assert value in str(failure.value)
