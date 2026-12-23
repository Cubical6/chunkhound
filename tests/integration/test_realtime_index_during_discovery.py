"""A directory scan must preserve file changes indexed by realtime mid-scan."""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chunkhound.core.config.indexing_config import IndexingConfig
from chunkhound.core.types.common import Language
from chunkhound.parsers.parser_factory import create_parser_for_language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.directory_indexing_service import DirectoryIndexingService
from chunkhound.services.indexing_coordinator import (
    DiscoveryResult,
    IndexingCoordinator,
)
from chunkhound.utils import file_patterns


async def _wait_until_entered(entered: threading.Event) -> None:
    while not entered.is_set():
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_scan_preserves_realtime_file_additions_and_deletions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path.resolve() / "project"
    project.mkdir()
    old_path = project / "old.py"
    old_path.write_text("def old():\n    return 1\n", encoding="utf-8")
    (project / "keep.py").write_text("def keep():\n    return 2\n", encoding="utf-8")
    new_path = project / "new.py"

    db = DuckDBProvider(tmp_path / "chunks.db", base_directory=project)
    db.connect()
    try:
        config = SimpleNamespace(
            indexing=IndexingConfig(
                include=["**/*.py"],
                discovery_backend="python",
                parallel_discovery=False,
            ),
        )
        coordinator = IndexingCoordinator(
            db,
            project,
            language_parsers={
                Language.PYTHON: create_parser_for_language(Language.PYTHON)
            },
            config=config,
        )
        service = DirectoryIndexingService(
            indexing_coordinator=coordinator, config=config
        )

        def indexed_paths() -> set[str]:
            rows = db.execute_query("SELECT path FROM files", [])
            return {row["path"] for row in rows}

        await service.process_directory(project, no_embeddings=True)
        assert indexed_paths() == {"keep.py", "old.py"}

        entered, gate = threading.Event(), threading.Event()
        original_walk = coordinator._walk_directory_with_excludes

        def walk_then_block(*args: Any, **kwargs: Any) -> DiscoveryResult:
            files = original_walk(*args, **kwargs)
            entered.set()
            assert gate.wait(timeout=5.0), "Discovery blocked realtime indexing"
            return files

        monkeypatch.setattr(
            coordinator, "_walk_directory_with_excludes", walk_then_block
        )
        scan = asyncio.create_task(
            service.process_directory(project, no_embeddings=True)
        )
        try:
            await asyncio.wait_for(_wait_until_entered(entered), timeout=5.0)
            new_path.write_text("def new():\n    return 3\n", encoding="utf-8")
            await coordinator.process_file(new_path)
            old_path.unlink()
            await coordinator.remove_file(str(old_path))
            assert indexed_paths() == {"keep.py", "new.py"}
        finally:
            gate.set()
            await scan

        assert indexed_paths() == {"keep.py", "new.py"}
    finally:
        db.close()


@pytest.mark.asyncio
async def test_incomplete_scan_preserves_unread_rows_after_realtime_indexing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path.resolve() / "project"
    unreadable = project / "unreadable"
    unreadable.mkdir(parents=True)
    hidden = unreadable / "hidden.py"
    hidden.write_text("def hidden():\n    return 1\n", encoding="utf-8")
    keep = project / "keep.py"
    keep.write_text("def keep():\n    return 2\n", encoding="utf-8")
    new_path = project / "new.py"
    hidden_key = hidden.relative_to(project).as_posix()

    db = DuckDBProvider(tmp_path / "chunks.db", base_directory=project)
    db.connect()
    try:
        config = SimpleNamespace(
            indexing=IndexingConfig(
                include=["**/*.py"],
                discovery_backend="python",
                parallel_discovery=False,
            ),
        )
        coordinator = IndexingCoordinator(db, project, config=config)
        service = DirectoryIndexingService(
            indexing_coordinator=coordinator, config=config
        )

        def indexed_paths() -> set[str]:
            rows = db.execute_query("SELECT path FROM files", [])
            return {row["path"] for row in rows}

        await service.process_directory(project, no_embeddings=True)
        assert indexed_paths() == {"keep.py", hidden_key}

        entered, gate = threading.Event(), threading.Event()
        original_scan = file_patterns._rust_scan_files_counted

        def partial_scan_then_block(*args: Any, **kwargs: Any) -> tuple[list[str], int]:
            files, errors = original_scan(*args, **kwargs)
            # Simulate the scanner being denied access to this subtree, even
            # on platforms or in CI environments where chmod cannot deny reads.
            readable = [p for p in files if not Path(p).is_relative_to(unreadable)]
            entered.set()
            assert gate.wait(timeout=5.0), "Discovery blocked realtime indexing"
            return readable, errors + 1

        monkeypatch.setattr(
            file_patterns, "_rust_scan_files_counted", partial_scan_then_block
        )
        # Give the bulk run a changed file of its own, so it must run the
        # Rust pipeline rather than only taking the no-work precheck path.
        keep.write_text("def keep():\n    return 200\n", encoding="utf-8")
        scan = asyncio.create_task(
            service.process_directory(project, no_embeddings=True)
        )
        try:
            await asyncio.wait_for(_wait_until_entered(entered), timeout=5.0)
            new_path.write_text("def new():\n    return 3\n", encoding="utf-8")
            result = await coordinator.process_file(new_path)
            assert result["status"] == "success", result
        finally:
            gate.set()
            stats = await scan

        assert stats.files_processed >= 1
        assert indexed_paths() == {"keep.py", "new.py", hidden_key}
    finally:
        db.close()
