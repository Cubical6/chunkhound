"""Keep workflow actions and runner images pinned across upstream syncs."""

import re
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
ACTION_FILES = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))
WORKFLOW_FILES = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# What: an action reference ending in a full commit SHA. Why: the suffix must be exact. Example: "owner/action@" plus 40 hex digits.
PINNED_ACTION = re.compile(r""".+ @ [0-9a-fA-F]{40} \Z""", re.VERBOSE)
# What: a floating runner label with optional suffix, including within expressions. Why: labels can be embedded in fromJSON strings. Example: "macos-latest-xlarge".
LATEST_RUNNER = re.compile(
    r"""(?<![\w-]) [\w-]+ -latest (?: -[\w-]+ )? (?![\w-])""", re.VERBOSE
)


def _values(value: object) -> list[object]:
    if isinstance(value, dict):
        return [value] + [item for child in value.values() for item in _values(child)]
    if isinstance(value, list):
        return [item for child in value for item in _values(child)]
    return [value]


@pytest.mark.parametrize("path", WORKFLOW_FILES + ACTION_FILES, ids=str)
def test_external_actions_are_pinned(path: Path) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for value in _values(document):
        if isinstance(value, dict) and "uses" in value:
            reference = value["uses"]
            if not reference.startswith("./"):
                assert PINNED_ACTION.fullmatch(reference), f"{path}: {reference}"


@pytest.mark.parametrize(
    ("value", "matches"),
    [
        ("windows-latest", True),
        ('fromJSON(\'["ubuntu-latest", "windows-2025"]\')', True),
        ("linux-gpu-latest", True),
        ("macos-latest-xlarge", True),
        ("ubuntu-26.04", False),
        ("ubuntu-24.04-arm", False),
        ("macos-15-intel", False),
    ],
)
def test_latest_runner_pattern(value: str, matches: bool) -> None:
    assert bool(LATEST_RUNNER.search(value)) is matches


@pytest.mark.parametrize("path", WORKFLOW_FILES, ids=str)
def test_runner_labels_are_pinned(path: Path) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job in document.get("jobs", {}).values():
        matrix = job.get("strategy", {}).get("matrix", {})
        for value in _values([job.get("runs-on"), matrix]):
            if isinstance(value, str):
                assert not LATEST_RUNNER.search(value), f"{path}: {value}"
