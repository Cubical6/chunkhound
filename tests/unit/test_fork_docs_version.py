"""Pin the fork docs version contract at the shell and CI boundaries."""

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from tests.unit.test_docs_version_workflow_contract import (
    CI_PYTHON_SETUP_USES,
    RESOLVER_RUN,
    _build_site_steps,
    _find_step_index,
    _run_resolver,
    _setup_steps,
)


def _git(cwd: Path, *args: str) -> str:
    """Run Git in a disposable checkout and return its output."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=30
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Set up a disposable Git history without invoking developer hooks."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git(repo_dir, "init")
    hooks = tmp_path / "empty-hooks"
    hooks.mkdir()
    _git(repo_dir, "config", "core.hooksPath", str(hooks))
    _git(repo_dir, "config", "user.name", "Docs Version Tests")
    _git(repo_dir, "config", "user.email", "docs@example.invalid")
    _git(repo_dir, "config", "commit.gpgsign", "false")
    _git(repo_dir, "config", "tag.gpgsign", "false")
    _git(repo_dir, "commit", "--allow-empty", "-m", "initial")
    return repo_dir


def test_exports_public_package_version_despite_fork_tags(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "tag", "v6.1.0")
    _git(repo, "commit", "--allow-empty", "-m", "first fork change")
    _git(repo, "commit", "--allow-empty", "-m", "second fork change")
    _git(repo, "tag", "fork-latest")
    _git(repo, "tag", "fork-v9.9.9")
    github_env = tmp_path / "github.env"

    _run_resolver(repo, check=True, env_updates={"GITHUB_ENV": str(github_env)})

    assert github_env.read_text(encoding="utf-8") == (
        "CHUNKHOUND_DOCS_VERSION=6.1.1.dev2\n"
    )


def test_exports_exact_version_from_subdirectory(repo: Path, tmp_path: Path) -> None:
    _git(repo, "tag", "v6.1.0")
    site = repo / "site"
    site.mkdir()
    github_env = tmp_path / "github.env"

    _run_resolver(site, check=True, env_updates={"GITHUB_ENV": str(github_env)})

    assert github_env.read_text(encoding="utf-8") == "CHUNKHOUND_DOCS_VERSION=6.1.0\n"


@pytest.mark.skipif(os.name == "nt", reason="The uv stub is a POSIX executable")
def test_reports_uv_failure_without_exporting(tmp_path: Path) -> None:
    uv = tmp_path / "uv"
    uv.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
    uv.chmod(0o755)
    github_env = tmp_path / "github.env"
    path = os.pathsep.join((str(tmp_path), os.environ.get("PATH", os.defpath)))

    result = _run_resolver(
        tmp_path, check=False, env_updates={"GITHUB_ENV": str(github_env), "PATH": path}
    )

    assert result.returncode == 1
    assert "Unable to resolve docs version: uv run: exit 42" in result.stderr
    assert not github_env.exists()


def test_fails_without_reachable_version_tag(repo: Path, tmp_path: Path) -> None:
    _git(repo, "tag", "fork-latest")
    _git(repo, "tag", "fork-v9.9.9")
    github_env = tmp_path / "github.env"

    result = _run_resolver(
        repo, check=False, env_updates={"GITHUB_ENV": str(github_env)}
    )

    assert result.returncode == 1
    assert "Unable to resolve docs version:" in result.stderr
    assert "no reachable version tag" in result.stderr
    assert not github_env.exists()


def test_rejects_shallow_history_even_with_visible_version_tag(
    repo: Path, tmp_path: Path
) -> None:
    _git(repo, "commit", "--allow-empty", "-m", "release")
    _git(repo, "tag", "v6.1.0")
    clone = tmp_path / "shallow"
    _git(
        tmp_path,
        "clone",
        "--config",
        f"core.hooksPath={tmp_path / 'empty-hooks'}",
        "--depth",
        "1",
        repo.as_uri(),
        str(clone),
    )
    assert _git(clone, "tag", "--points-at", "HEAD") == "v6.1.0"
    github_env = tmp_path / "github.env"

    result = _run_resolver(
        clone, check=False, env_updates={"GITHUB_ENV": str(github_env)}
    )

    assert result.returncode == 1
    assert "Unable to resolve docs version:" in result.stderr
    assert "shallow Git history" in result.stderr
    assert not github_env.exists()


def test_site_action_fetches_upstream_tags_and_installs_uv_before_resolving() -> None:
    steps = _build_site_steps()
    fetch = _find_step_index(
        steps,
        "upstream version tags fetch",
        lambda step: step.get("name") == "Fetch upstream version tags (runner only)",
    )
    setup = _find_step_index(
        steps, "Python setup", lambda step: step.get("uses") == CI_PYTHON_SETUP_USES
    )
    resolve = _find_step_index(
        steps, "docs version resolver", lambda step: step.get("run") == RESOLVER_RUN
    )
    assert fetch < setup < resolve
    resolve_condition = "inputs.resolve-version == 'true'"
    assert steps[fetch]["if"] == steps[resolve]["if"] == resolve_condition
    assert shlex.split(steps[fetch]["run"])[-5:] == [
        "git",
        "fetch",
        "--no-tags",
        "https://github.com/chunkhound/chunkhound.git",
        "+refs/tags/v*:refs/tags/v*",
    ]
    assert any(
        step.get("uses", "").startswith("astral-sh/setup-uv@")
        for step in _setup_steps({"steps": steps})
    )
