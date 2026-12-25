"""Index simulation and storage must agree on workspace ignore rules."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("setting", [True, False])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("enclosing", [False, True])
def test_simulate_lists_the_files_a_real_index_stores(
    tmp_path: Path, setting: bool, nested: bool, enclosing: bool
) -> None:
    outer = tmp_path / "outer"
    workspace = outer / "ws"
    workspace.mkdir(parents=True)
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("CHUNKHOUND_")},
        "CHUNKHOUND_NO_RICH": "1",
    }
    if enclosing:
        result = subprocess.run(
            ["git", "init", str(outer)], capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr
        (outer / ".gitignore").write_text("outer_ignored.py\n")

    (workspace / ".gitignore").write_text("data.py\nsecret/\n")
    (workspace / "sub").mkdir()
    (workspace / "sub" / ".gitignore").write_text("x.py\n")
    (workspace / "secret").mkdir()
    for name in (
        "data.py",
        "keep.py",
        "outer_ignored.py",
        "secret/s.py",
        "sub/x.py",
        "sub/y.py",
    ):
        (workspace / name).write_text("value = 1\n")

    if nested:
        repo = workspace / "repo"
        repo.mkdir()
        result = subprocess.run(
            ["git", "init", str(repo)], capture_output=True, text=True, timeout=30
        )
        assert result.returncode == 0, result.stderr
        (repo / ".gitignore").write_text("own.py\n")
        for name in ("own.py", "data.py", "a.py"):
            (repo / name).write_text("value = 1\n")

    options = []
    if setting:
        # Without this flag the CLI always sets the value to False.
        options.append("--nonrepo-gitignore")
    else:
        (workspace / ".chunkhound.json").write_text(
            json.dumps({"indexing": {"workspace_gitignore_nonrepo": False}})
        )

    command = [
        sys.executable,
        "-m",
        "chunkhound.api.cli.main",
        "index",
        str(workspace),
        "--db",
        str(tmp_path / "db"),
        *options,
    ]
    simulated = subprocess.run(
        [*command, "--simulate", "--json"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert simulated.returncode == 0, simulated.stderr
    simulated_paths = {item["path"] for item in json.loads(simulated.stdout)["files"]}

    indexed = subprocess.run(
        [*command, "--no-embeddings"],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert indexed.returncode == 0, indexed.stderr
    databases = list((tmp_path / "db").rglob("*.db"))
    assert len(databases) == 1
    with duckdb.connect(str(databases[0]), read_only=True) as connection:
        stored_paths = {
            row[0] for row in connection.execute("select path from files").fetchall()
        }

    expected = {"keep.py", "outer_ignored.py", "sub/y.py"}
    if not setting:
        expected.update({"data.py", "secret/s.py", "sub/x.py"})
    if nested:
        expected.update({"repo/a.py", "repo/data.py"})
    assert stored_paths == expected
    assert simulated_paths == stored_paths
