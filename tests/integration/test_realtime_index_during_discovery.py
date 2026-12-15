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
from chunkhound.services.indexing_coordinator import IndexingCoordinator


@pytest.mark.asyncio
@pytest.mark.parametrize("pipeline", ["python", "rust"])
async def test_scan_preserves_realtime_file_additions_and_deletions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pipeline: str
) -> None:
    if pipeline == "rust":
        native = pytest.importorskip("chunkhound_native")
        if not hasattr(native, "IndexingPipeline"):
            pytest.skip("native indexing pipeline unavailable")
    monkeypatch.setenv("CHUNKHOUND_USE_RUST", "1" if pipeline == "rust" else "0")

    project = tmp_path.resolve() / "project"
    project.mkdir()
    old_path = project / "old.py"
    old_path.write_text("def old():\n    return 1\n", encoding="utf-8")
    (project / "keep.py").write_text("def keep():\n    return 2\n", encoding="utf-8")
    new_path = project / "new.py"

    db_path = tmp_path / "chunks.db" if pipeline == "rust" else ":memory:"
    db = DuckDBProvider(db_path, base_directory=project)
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
        assert coordinator.resolve_rust_pipeline_decision() == (pipeline == "rust")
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

        def walk_then_block(*args: Any, **kwargs: Any) -> list[Path]:
            files = original_walk(*args, **kwargs)
            entered.set()
            assert gate.wait(timeout=5.0), "Discovery blocked realtime indexing"
            return files

        async def wait_until_entered() -> None:
            while not entered.is_set():
                await asyncio.sleep(0.01)

        monkeypatch.setattr(
            coordinator, "_walk_directory_with_excludes", walk_then_block
        )
        scan = asyncio.create_task(
            service.process_directory(project, no_embeddings=True)
        )
        try:
            await asyncio.wait_for(wait_until_entered(), timeout=5.0)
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
