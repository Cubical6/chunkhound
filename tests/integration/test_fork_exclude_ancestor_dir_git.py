import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _git_init_and_commit(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")


def test_git_discovery_excludes_only_directories_inside_root(tmp_path: Path) -> None:
    repo = tmp_path / "build" / "myrepo"
    included = repo / "src" / "a.py"
    excluded = repo / "build" / "out.py"
    for path in (included, excluded):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n")
    _git_init_and_commit(repo)

    env = os.environ.copy()
    env["CHUNKHOUND_NO_RICH"] = "1"
    env["CHUNKHOUND_INDEXING__DISCOVERY_BACKEND"] = "git"
    p = subprocess.run(
        ["uv", "run", "chunkhound", "index", "--simulate", str(repo), "--sort", "path"],
        capture_output=True,
        text=True,
        env=env,
        timeout=90,
    )
    assert p.returncode == 0, p.stderr
    out = set(ln.strip() for ln in p.stdout.splitlines() if ln.strip())
    assert included.resolve().relative_to(repo.resolve()).as_posix() in out
    assert excluded.resolve().relative_to(repo.resolve()).as_posix() not in out
