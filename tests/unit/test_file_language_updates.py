"""File language changes commit or roll back with the corresponding chunks."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any, Never

import duckdb
import pytest

from chunkhound.core.models.chunk import Chunk
from chunkhound.core.models.file import File
from chunkhound.core.types.common import (
    ChunkType,
    FileId,
    FilePath,
    Language,
    LineNumber,
    Timestamp,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator

_PATH = FilePath("sample.php")
_ORIGINAL = File(_PATH, Timestamp(1.0), Language.TEXT, 20, content_hash="old")
_EDITED = File(_PATH, Timestamp(2.0), Language.PHP, 40, content_hash="new")
_LANGUAGE_INDEX = "SELECT index_name FROM duckdb_indexes() WHERE index_name = ?"


@contextmanager
def _open_db(path: Path) -> Iterator[DuckDBProvider]:
    """Open an index with all handles closed again on exit."""
    db = DuckDBProvider(path, base_directory=path.parent)
    db.connect()
    try:
        yield db
    finally:
        db.disconnect()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[DuckDBProvider]:
    """Supply a fresh file-backed index."""
    with _open_db(tmp_path / "index.duckdb") as provider:
        yield provider


def _seed_file(db: DuckDBProvider) -> int:
    """Store the original file with two chunks available for an edit."""
    file_id = db.insert_file(_ORIGINAL)
    db.insert_chunks_batch(
        [
            Chunk(
                symbol=symbol,
                start_line=LineNumber(line),
                end_line=LineNumber(line),
                code=symbol,
                chunk_type=ChunkType.PARAGRAPH,
                file_id=FileId(file_id),
                language=Language.TEXT,
            )
            for line, symbol in enumerate(("retained", "removed"), start=1)
        ]
    )
    return file_id


def _file_row(db: DuckDBProvider) -> dict[str, Any]:
    """Read raw file metadata so a missing language is not normalized."""
    row = db.get_file_by_path(_PATH)
    assert isinstance(row, dict)
    return row


def _plan_edit(
    _file_id: int, chunks: list[Chunk]
) -> tuple[list[int], list[Chunk], list[Chunk]]:
    """Keep one row in place, remove another, and add its replacement."""
    kept, removed = chunks
    assert removed.id is not None
    return (
        [removed.id],
        [replace(kept, language=Language.PHP)],
        [
            replace(
                removed, id=None, symbol="added", code="added", language=Language.PHP
            )
        ],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy_index", [False, True], ids=["no-index", "legacy-index"]
)
async def test_store_updates_language_and_chunks_after_reopen(
    tmp_path: Path, legacy_index: bool
) -> None:
    db_path = tmp_path / "index.duckdb"
    index_args = ["idx_files_language"]
    with _open_db(db_path) as db:
        assert db.execute_query(_LANGUAGE_INDEX, index_args) == []
        file_id = _seed_file(db)
        old_kept, old_removed = db.get_chunks_by_file_id(file_id, as_model=True)
        assert isinstance(old_kept, Chunk) and isinstance(old_removed, Chunk)
    if legacy_index:
        with duckdb.connect(str(db_path)) as conn:
            conn.execute("CREATE INDEX idx_files_language ON files(language)")
            assert conn.execute(_LANGUAGE_INDEX, index_args).fetchall() == [
                ("idx_files_language",)
            ]

    with _open_db(db_path) as db:
        assert db.execute_query(_LANGUAGE_INDEX, index_args) == []
        await db.store_file_result_async(_EDITED, _plan_edit)
        row = _file_row(db)
        chunks = db.get_chunks_by_file_id(file_id, as_model=True)

    assert (row["id"], row["language"], row["content_hash"]) == (file_id, "php", "new")
    kept, added = chunks
    assert kept == replace(old_kept, language=Language.PHP)
    assert isinstance(added, Chunk)
    assert (added.symbol, added.language) == ("added", Language.PHP)
    assert added.id not in (None, old_kept.id, old_removed.id)
    with _open_db(db_path) as db:
        assert _file_row(db) == row
        assert db.get_chunks_by_file_id(file_id, as_model=True) == chunks


def test_insert_existing_file_stores_language(db: DuckDBProvider) -> None:
    file_id = _seed_file(db)
    chunks = db.get_chunks_by_file_id(file_id)

    assert db.insert_file(_EDITED) == file_id

    assert _file_row(db)["language"] == "php"
    assert db.get_chunks_by_file_id(file_id) == chunks


def test_update_file_without_language_preserves_it(db: DuckDBProvider) -> None:
    file_id = _seed_file(db)
    before = _file_row(db)

    db.update_file(file_id, size_bytes=123, mtime=3.0)

    row = _file_row(db)
    assert row["language"] == "text"
    assert row["size"] == 123
    assert row["modified_time"] > before["modified_time"]


@pytest.mark.asyncio
@pytest.mark.parametrize("language", [None, "unknown"], ids=["null", "unknown"])
@pytest.mark.parametrize("content_hash", ["old", "new"], ids=["same-hash", "new-hash"])
async def test_skip_updates_language_and_respects_chunk_hash(
    db: DuckDBProvider, language: str | None, content_hash: str
) -> None:
    file_id = _seed_file(db)
    chunks = db.get_chunks_by_file_id(file_id)
    expected_chunks = chunks if content_hash == _ORIGINAL.content_hash else []

    await db.record_skipped_file_async(
        _PATH, _PATH, ".php", 40, 2.0, language, content_hash, "skipped"
    )

    row = _file_row(db)
    assert (row["id"], row["language"], row["content_hash"]) == (
        file_id,
        language,
        content_hash,
    )
    assert db.get_chunks_by_file_id(file_id) == expected_chunks


@pytest.mark.asyncio
async def test_failed_live_chunk_plan_rolls_back_language_and_chunks(
    db: DuckDBProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_id = _seed_file(db)
    row = _file_row(db)
    chunks = db.get_chunks_by_file_id(file_id)
    path = tmp_path / _PATH
    path.write_text("<?php\nfunction example() { return 1; }\n", encoding="utf-8")
    coordinator = IndexingCoordinator(db, tmp_path)

    def fail_plan(*_args: object) -> Never:
        """Fail planning after the existing row has been updated."""
        raise RuntimeError("plan failed")

    monkeypatch.setattr(coordinator, "_plan_chunk_changes", fail_plan)

    outcome = await coordinator.process_file(path, skip_embeddings=True)

    assert outcome["status"] == "error"
    assert [error["error"] for error in outcome["errors"]] == ["plan failed"]
    assert _file_row(db) == row
    assert db.get_chunks_by_file_id(file_id) == chunks


@pytest.mark.asyncio
async def test_cancelled_store_rolls_back_language_and_chunks(
    db: DuckDBProvider,
) -> None:
    file_id = _seed_file(db)
    row = _file_row(db)
    chunks = db.get_chunks_by_file_id(file_id)
    loop = asyncio.get_running_loop()
    planning = asyncio.Event()
    release = Event()
    timeout = 10

    def paused_plan(
        file_id: int, chunks: list[Chunk]
    ) -> tuple[list[int], list[Chunk], list[Chunk]]:
        """Hold the database worker after the file update until cancellation."""
        loop.call_soon_threadsafe(planning.set)
        assert release.wait(2 * timeout), "Database worker was not released"
        return _plan_edit(file_id, chunks)

    task = asyncio.create_task(db.store_file_result_async(_EDITED, paused_plan))
    try:
        await asyncio.wait_for(planning.wait(), timeout=timeout)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=timeout)

    # The read queues behind the released write on the serial database executor.
    assert await db.get_file_by_path_async(_PATH) == row
    assert db.get_chunks_by_file_id(file_id) == chunks


@pytest.mark.asyncio
async def test_failed_skip_upsert_restores_language_and_deleted_chunks(
    db: DuckDBProvider,
) -> None:
    file_id = _seed_file(db)
    row = _file_row(db)
    chunks = db.get_chunks_by_file_id(file_id)

    # The size fails conversion to INTEGER during the upsert, after chunk deletion.
    with pytest.raises(duckdb.ConversionException, match="INT32"):
        await db.record_skipped_file_async(
            _PATH, _PATH, ".php", 2**31, 2.0, None, "new", "binary_file"
        )

    assert _file_row(db) == row
    assert db.get_chunks_by_file_id(file_id) == chunks
