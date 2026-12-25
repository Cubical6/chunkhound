"""Exercise the rolling release step against a local Git history."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]

ROOT = Path(__file__).resolve().parents[2]
REF = "refs/tags/fork-latest"
pytestmark = pytest.mark.skipif(
    os.name == "nt" or not all(shutil.which(tool) for tool in ("git", "bash", "jq")),
    reason="requires git, bash, and jq on a POSIX runner",
)

FAKE_GH = r"""#!/bin/bash
# Simulate release API calls in the test repo; unknown calls exit with an error.
set -euo pipefail
printf '%s\n' "$*" >> gh.log
repo="repos/$GH_REPO"
ref=refs/tags/fork-latest
case "$*" in
  "api $repo/releases/latest")
    echo 'gh: Not Found (HTTP 404)' >&2
    exit 1
    ;;
  "api $repo/git/matching-refs/tags/fork-latest --jq "*)
    if sha="$(git rev-parse --verify --quiet "$ref")"; then
      jq -nc --arg ref "$ref" --arg sha "$sha" \
        '[{ref: $ref, object: {type: "commit", sha: $sha}}]'
    else
      echo '[]'
    fi | jq -r "$4"
    ;;
  "api $repo/compare/"*" --jq "*)
    if [[ "$FAIL_COMPARE" == 1 ]]; then
      echo '{"message":"Not Found"}'
      echo 'gh: Not Found (HTTP 404)' >&2
      exit 1
    fi
    range="${2##*/}"
    base="${range%%...*}"
    head="${range##*...}"
    if [[ "$base" == "$head" ]]; then
      status=identical
    elif git merge-base --is-ancestor "$base" "$head"; then
      status=ahead
    elif git merge-base --is-ancestor "$head" "$base"; then
      status=behind
    else
      status=diverged
    fi
    jq -nc --arg status "$status" '{status: $status}' | jq -r "$4"
    ;;
  "api --method PATCH $repo/git/$ref -f sha="*" -F force=true")
    git update-ref "$ref" "${6#sha=}"
    ;;
  "api --method POST $repo/git/refs -f ref=$ref -f sha="*)
    git update-ref "${6#ref=}" "${8#sha=}"
    ;;
  "api --paginate $repo/releases --jq "*) jq -r "$5" <<< "$RELEASES" ;;
  "release edit fork-latest "*|"release create fork-latest "*) ;;
  "release upload fork-latest "*" --clobber") ;;
  *) printf 'Unexpected gh call: %s\n' "$*" >&2; exit 2 ;;
esac
"""


def publish_script() -> str:
    """Load the actual release step without changing its shell commands."""
    workflow = ROOT / ".github/workflows/fork-release.yml"
    with workflow.open(encoding="utf-8") as source:
        steps = yaml.safe_load(source)["jobs"]["publish"]["steps"]
    for step in steps:
        if step.get("name") == "Move rolling tag and publish (manifest last)":
            script = step["run"]
            assert isinstance(script, str)
            return script
    raise AssertionError("Rolling release publish step not found")


@pytest.mark.parametrize(
    ("tag_on", "build", "compare_fails"),
    [
        pytest.param("new", "old", False, id="older"),
        pytest.param("new", "new", False, id="same"),
        pytest.param("old", "new", False, id="newer"),
        pytest.param(None, "new", False, id="no-tag"),
        pytest.param("new", "old", True, id="compare-fails"),
    ],
)
def test_rolling_publish(
    tmp_path: Path, tag_on: str | None, build: str, compare_fails: bool
) -> None:
    env = dict(
        os.environ,
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_AUTHOR_NAME="Release Test",
        GIT_AUTHOR_EMAIL="release@example.invalid",
        GIT_COMMITTER_NAME="Release Test",
        GIT_COMMITTER_EMAIL="release@example.invalid",
        GH_REPO="Cubical6/chunkhound",
        VERSION="6.1.1.dev2+gabcdef",
        FAIL_COMPARE="1" if compare_fails else "0",
        RELEASES='[{"tag_name":"fork-latest","id":1}]' if tag_on else "[]",
    )

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            encoding="utf-8",
            check=True,
            timeout=30,
        ).stdout.strip()

    git("init", "--template=")
    notes = Path("scripts/fork_release_notes.py")
    (tmp_path / notes.parent).mkdir()
    shutil.copyfile(ROOT / notes, tmp_path / notes)
    changelog = tmp_path / "CHANGELOG.fork.md"
    changelog.write_text("## Fixed\n- **A fix**\n", encoding="utf-8")
    git("add", ".")
    commits = {}
    for name in ("old", "new"):
        git("commit", "--allow-empty", "-m", f"Build {name}")
        commits[name] = git("rev-parse", "HEAD")
    target = commits[build]
    if tag_on is not None:
        git("update-ref", REF, commits[tag_on])
    assets = tmp_path / "release-assets"
    assets.mkdir()
    for name in ("build.tar", "SHA256SUMS", "manifest.json"):
        (assets / name).touch()
    fake = tmp_path / "bin" / "gh"
    fake.parent.mkdir()
    fake.write_text(FAKE_GH, encoding="utf-8")
    fake.chmod(0o755)
    env["PATH"] = str(fake.parent) + os.pathsep + os.environ["PATH"]
    env["GITHUB_SHA"] = target

    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", publish_script()],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )
    calls = (tmp_path / "gh.log").read_text(encoding="utf-8").splitlines()
    writes = [call for call in calls if call.startswith(("api --method ", "release "))]
    output = result.stdout.splitlines()
    warnings = [line for line in output if line.startswith("::warning")]
    if compare_fails or (tag_on == "new" and build == "old"):
        assert git("rev-parse", REF) == commits["new"]
        assert not writes
        if compare_fails:
            assert result.returncode != 0
            assert "gh: Not Found (HTTP 404)" in result.stderr
        else:
            assert result.returncode == 0, result.stderr
            assert len(warnings) == 1
            assert target in warnings[0] and commits["new"] in warnings[0]
            assert "left unchanged" in warnings[0]
        return

    assert result.returncode == 0, result.stderr
    assert git("rev-parse", REF) == target
    assert not warnings
    mutation, release, archives, manifest = writes
    repo = f"repos/{env['GH_REPO']}"
    if tag_on is None:
        assert mutation == (
            f"api --method POST {repo}/git/refs -f ref={REF} -f sha={target}"
        )
        assert release.startswith("release create fork-latest ")
    else:
        assert mutation == (
            f"api --method PATCH {repo}/git/{REF} -f sha={target} -F force=true"
        )
        assert release.startswith("release edit fork-latest ")
    assert archives == (
        "release upload fork-latest release-assets/build.tar "
        "release-assets/SHA256SUMS --clobber"
    )
    assert manifest == (
        "release upload fork-latest release-assets/manifest.json --clobber"
    )
