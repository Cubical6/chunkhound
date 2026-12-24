"""The daemon must serve IPC while directory discovery is blocked on I/O."""

import asyncio
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chunkhound.core.config.indexing_config import IndexingConfig
from chunkhound.daemon import ipc
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services import indexing_coordinator
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.mcp.conftest import DaemonHarness

requires_git = pytest.mark.skipif(shutil.which("git") is None, reason="git required")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "step",
    [
        pytest.param("_get_or_detect_repo_roots", id="repo-roots", marks=requires_git),
        pytest.param("_discover_files_via_git", id="git", marks=requires_git),
        pytest.param("_walk_directory_with_excludes", id="sequential"),
        pytest.param("load_gitignore_patterns", id="parallel-load-gitignore"),
    ],
)
async def test_daemon_registers_and_answers_ping_during_discovery(
    daemon_harness: DaemonHarness,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    project = tmp_path.resolve() / "project"
    project.mkdir()
    loose = project / "loose.py"
    loose.write_text("x = 1\n", encoding="utf-8")
    expected = {loose}
    mixed = step in {"_get_or_detect_repo_roots", "_discover_files_via_git"}
    parallel = step == "load_gitignore_patterns"
    if mixed:
        repo = project / "repo"
        repo.mkdir()
        tracked = repo / "tracked.py"
        tracked.write_text("y = 2\n", encoding="utf-8")
        for args in [("init",), ("add", "tracked.py")]:
            subprocess.run(
                ["git", "-C", str(repo), *args], check=True, capture_output=True
            )
        expected = {loose, tracked}
    elif parallel:
        left = project / "left" / "a.py"
        right = project / "right" / "b.py"
        for path in (left, right):
            path.parent.mkdir()
            path.write_text("y = 2\n", encoding="utf-8")
        expected = {loose, left, right}

    cfg = IndexingConfig(
        include=["**/*.py"],
        discovery_backend="auto" if mixed else "python",
        parallel_discovery=parallel,
        min_dirs_for_parallel=2,
        max_discovery_workers=2,
    )
    db = DuckDBProvider(":memory:", base_directory=project)
    coordinator = IndexingCoordinator(db, project, config=SimpleNamespace(indexing=cfg))
    target = indexing_coordinator if parallel else coordinator
    original = getattr(target, step)
    entered = threading.Event()
    gate = threading.Event()
    finished = threading.Event()

    def block_first_call(*args: Any, **kwargs: Any) -> Any:
        if entered.is_set():
            return original(*args, **kwargs)
        entered.set()
        try:
            gate.wait(timeout=5.0)
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(target, step, block_first_call)

    async def wait_until_entered() -> None:
        while not entered.is_set():
            await asyncio.sleep(0.01)

    discovery = asyncio.create_task(
        coordinator._discover_files(
            project, cfg.include, [], parallel_discovery=parallel
        )
    )
    try:
        await asyncio.wait_for(wait_until_entered(), timeout=5.0)
        await asyncio.wait_for(daemon_harness.connect_and_register(), timeout=10.0)
        assert await ipc.authenticated_ping(daemon_harness.address, auth_token=None)
        assert not finished.is_set(), "Discovery blocked the daemon's IPC loop"
    finally:
        gate.set()
        discovered = await discovery

    assert set(discovered) == expected
