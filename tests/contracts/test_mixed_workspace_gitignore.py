"""Git-backed indexing respects ignore rules in mixed workspaces."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import duckdb
import pytest


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
@pytest.mark.parametrize("backend", ["auto", "git"])
@pytest.mark.parametrize(
    ("gitignore", "exclude_mode", "stores_workspace_data"),
    [
        pytest.param("datasets/\n!/datasets/\n", None, True, id="negation"),
        pytest.param("datasets/\n", "config_only", True, id="config-only"),
        pytest.param("datasets/\n", None, False, id="excluded"),
    ],
)
def test_git_backed_index_respects_workspace_ignore_rules(
    tmp_path: Path,
    backend: str,
    gitignore: str,
    exclude_mode: str | None,
    stores_workspace_data: bool,
) -> None:
    workspace = tmp_path / "ws"
    (workspace / "datasets").mkdir(parents=True)
    (workspace / ".gitignore").write_text(gitignore)
    (workspace / "top.py").write_text("value = 1\n")
    (workspace / "datasets" / "data.py").write_text("value = 2\n")

    repo = workspace / "repo"
    (repo / "datasets").mkdir(parents=True)
    result = subprocess.run(
        ["git", "init", str(repo)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    (repo / ".gitignore").write_text("ignored.py\n")
    (repo / "ignored.py").write_text("value = 3\n")
    (repo / "datasets" / "data.py").write_text("value = 4\n")

    if exclude_mode is not None:
        (workspace / ".chunkhound.json").write_text(
            json.dumps({"indexing": {"exclude_mode": exclude_mode, "exclude": []}})
        )

    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("CHUNKHOUND_")},
        "CHUNKHOUND_NO_RICH": "1",
    }
    db_path = tmp_path / "db"
    indexed = subprocess.run(
        [
            sys.executable,
            "-m",
            "chunkhound.api.cli.main",
            "index",
            str(workspace),
            "--db",
            str(db_path),
            "--discovery-backend",
            backend,
            "--no-embeddings",
        ],
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert indexed.returncode == 0, indexed.stderr
    databases = list(db_path.rglob("*.db"))
    assert len(databases) == 1
    with duckdb.connect(str(databases[0]), read_only=True) as connection:
        stored_paths = {
            row[0] for row in connection.execute("select path from files").fetchall()
        }

    expected = {"top.py", "repo/datasets/data.py"}
    if stores_workspace_data:
        expected.add("datasets/data.py")
    assert stored_paths == expected
