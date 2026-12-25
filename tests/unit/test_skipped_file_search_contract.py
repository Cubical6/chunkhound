"""Skip records preserve indexed content only when the file is unchanged."""

import json
import os
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from typing import Any

import duckdb
import pytest
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.core.config.indexing_config import IndexingConfig
from chunkhound.database_factory import DatabaseServices, create_services
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.database.serial_executor import (
    DatabaseTemporarilyUnavailableError,
)

_VECTOR = [1.0, 0.0, 0.0]


@pytest.fixture
def services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[DatabaseServices]:
    """Open a temporary index with real services and no external providers."""
    monkeypatch.setattr("chunkhound.registry._registry", None)
    config = Config(
        skip_layers={"env", "global", "local_config", "config_file"},
        database=DatabaseConfig(path=tmp_path / "index"),
        indexing=IndexingConfig(config_file_size_threshold_kb=1),
        target_dir=tmp_path,
        embeddings_disabled=True,
    )
    services = create_services(config.database.get_db_path(), config)
    try:
        yield services
    finally:
        services.provider.disconnect()


@pytest.fixture
def db(services: DatabaseServices) -> DuckDBProvider:
    """Expose the concrete provider for skip records and stored row checks."""
    assert isinstance(services.provider, DuckDBProvider)
    return services.provider


def _write_config(path: Path, value: str) -> None:
    path.write_text(json.dumps({"setting": value}), encoding="utf-8")


async def _index_config(services: DatabaseServices, path: Path, value: str) -> int:
    """Write and index a small config through the live indexing path."""
    _write_config(path, value)
    result = await services.indexing_coordinator.process_file(
        path, skip_embeddings=True
    )
    assert result["status"] == "success", result
    assert result["chunks"] > 0
    return result["file_id"]


async def _index_python_then_enable_timeout(
    services: DatabaseServices, path: Path
) -> int:
    """Index a small file, then configure subsequent parses to time out."""
    path.write_text("def old_content():\n    return 1\n", encoding="utf-8")
    coordinator = services.indexing_coordinator
    config = coordinator.config
    assert config is not None
    config.indexing.per_file_timeout_seconds = 0
    result = await coordinator.process_file(path, skip_embeddings=True)
    assert result["status"] == "success", result
    assert result["chunks"] > 0
    config.indexing.per_file_timeout_seconds = 1e-9
    config.indexing.per_file_timeout_min_size_kb = 0
    return result["file_id"]


def _embed_file(db: DuckDBProvider, file_id: int) -> set[int]:
    """Give every chunk of a file a searchable vector without a model call."""
    rows = db.execute_query("SELECT id FROM chunks WHERE file_id = ?", [file_id])
    chunk_ids = {row["id"] for row in rows}
    assert chunk_ids
    db.insert_embeddings_batch(
        [
            {
                "chunk_id": chunk_id,
                "provider": "test",
                "model": "mini",
                "embedding": _VECTOR,
                "dims": len(_VECTOR),
            }
            for chunk_id in chunk_ids
        ]
    )
    return chunk_ids


def _file_rows(db: DuckDBProvider, path: Path) -> list[dict[str, Any]]:
    """Read file metadata including the persisted skip reason."""
    return db.execute_query("SELECT * FROM files WHERE path = ?", [path.name])


def _embedding_rows(db: DuckDBProvider) -> list[dict[str, Any]]:
    """Read vectors directly so orphan rows cannot hide behind search joins."""
    return db.execute_query(f"SELECT * FROM embeddings_{len(_VECTOR)} ORDER BY id")


def _record_binary_skip(db: DuckDBProvider, path: Path, size: int = 8) -> None:
    """Store a binary skip with metadata distinct from the original content."""
    db.record_skipped_file(
        path=path.name,
        name=path.name,
        extension=path.suffix,
        size=size,
        mtime=1.0,
        language=None,
        content_hash="binary-content-hash",
        skip_reason="binary_file",
    )


@pytest.mark.asyncio
async def test_grown_config_disappears_from_search_until_reindexed(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.json"
    file_id = await _index_config(services, target, "old_content")
    chunk_ids = _embed_file(db, file_id)

    regex_hits, regex_page = db.search_regex("old_content")
    assert regex_hits
    assert regex_page["total"] == len(regex_hits)
    semantic_hits, semantic_page = db.search_semantic(_VECTOR, "test", "mini")
    assert {hit["chunk_id"] for hit in semantic_hits} == chunk_ids
    assert semantic_page["total"] == len(chunk_ids)

    neighbor = tmp_path / "other.json"
    neighbor_id = await _index_config(services, neighbor, "neighbor_content")
    neighbor_chunk_ids = _embed_file(db, neighbor_id)
    neighbor_chunks = db.get_chunks_by_file_id(neighbor_id)
    neighbor_embeddings = [
        row for row in _embedding_rows(db) if row["chunk_id"] in neighbor_chunk_ids
    ]
    assert len(neighbor_embeddings) == len(neighbor_chunk_ids)

    _write_config(target, "x" * 2048)
    result = await services.indexing_coordinator.process_file(
        target, skip_embeddings=True
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "large_config_file"
    (row,) = _file_rows(db, target)
    assert row["id"] == file_id
    assert row["skip_reason"] == "large_config_file"
    assert db.get_chunks_by_file_id(file_id) == []
    assert db.get_chunks_by_file_id(neighbor_id) == neighbor_chunks
    assert _embedding_rows(db) == neighbor_embeddings

    regex_hits, regex_page = db.search_regex("old_content")
    assert regex_hits == []
    assert regex_page["total"] == 0
    semantic_hits, semantic_page = db.search_semantic(
        _VECTOR, "test", "mini", path_filter=target.name
    )
    assert semantic_hits == []
    assert semantic_page["total"] == 0
    semantic_hits, semantic_page = db.search_semantic(_VECTOR, "test", "mini")
    assert {hit["chunk_id"] for hit in semantic_hits} == neighbor_chunk_ids
    assert semantic_page["total"] == len(neighbor_chunk_ids)

    await _index_config(services, target, "new_content")

    assert db.search_regex("new_content")[0]
    assert db.search_regex("old_content")[0] == []
    (row,) = _file_rows(db, target)
    assert row["skip_reason"] is None


@pytest.mark.asyncio
async def test_repeated_timeouts_keep_unchanged_file_searchable(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.py"
    file_id = await _index_python_then_enable_timeout(services, target)
    chunk_ids = _embed_file(db, file_id)
    chunks = db.get_chunks_by_file_id(file_id)
    embeddings = _embedding_rows(db)
    (row,) = _file_rows(db, target)
    content_hash = row["content_hash"]
    assert content_hash
    assert row["skip_reason"] is None
    coordinator = services.indexing_coordinator

    for _ in range(2):
        previous_mtime = row["modified_time"]
        stat = target.stat()
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        result = await coordinator.process_file(target, skip_embeddings=True)

        assert result["status"] == "skipped"
        assert result["reason"] == "timeout"
        (row,) = _file_rows(db, target)
        assert row["id"] == file_id
        assert row["skip_reason"] == "timeout"
        assert row["modified_time"] > previous_mtime
        assert row["content_hash"] == content_hash
        assert db.get_chunks_by_file_id(file_id) == chunks
        assert _embedding_rows(db) == embeddings
        assert db.search_regex("old_content")[0]
        semantic_hits, page = db.search_semantic(_VECTOR, "test", "mini")
        assert {hit["chunk_id"] for hit in semantic_hits} == chunk_ids
        assert page["total"] == len(chunk_ids)


@pytest.mark.asyncio
async def test_timeout_removes_changed_file_from_search(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.py"
    file_id = await _index_python_then_enable_timeout(services, target)
    _embed_file(db, file_id)
    (original_row,) = _file_rows(db, target)
    assert original_row["content_hash"]
    target.write_text("def replacement_content():\n    return 222\n", encoding="utf-8")

    coordinator = services.indexing_coordinator
    result = await coordinator.process_file(target, skip_embeddings=True)

    assert result["status"] == "skipped"
    assert result["reason"] == "timeout"
    (row,) = _file_rows(db, target)
    assert row["id"] == file_id
    assert row["skip_reason"] == "timeout"
    assert row["size"] == target.stat().st_size
    assert row["content_hash"] and row["content_hash"] != original_row["content_hash"]
    assert db.get_chunks_by_file_id(file_id) == []
    assert _embedding_rows(db) == []
    regex_hits, regex_page = db.search_regex("old_content")
    assert regex_hits == []
    assert regex_page["total"] == 0
    semantic_hits, semantic_page = db.search_semantic(_VECTOR, "test", "mini")
    assert semantic_hits == []
    assert semantic_page["total"] == 0


@pytest.mark.asyncio
async def test_binary_skip_removes_indexed_content(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "binary.json"
    file_id = await _index_config(services, target, "former_text")
    _embed_file(db, file_id)

    _record_binary_skip(db, target)

    (row,) = _file_rows(db, target)
    assert row["id"] == file_id
    assert row["skip_reason"] == "binary_file"
    assert db.get_chunks_by_file_id(file_id) == []
    assert _embedding_rows(db) == []


def test_skip_of_unindexed_path_creates_file_record(
    db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "unindexed.json"
    assert _file_rows(db, target) == []

    _record_binary_skip(db, target)

    (row,) = _file_rows(db, target)
    assert row["skip_reason"] == "binary_file"
    assert db.get_chunks_by_file_id(row["id"]) == []


@pytest.mark.asyncio
async def test_skip_upsert_failure_restores_file_chunks_and_embeddings(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.json"
    file_id = await _index_config(services, target, "old_content")
    _embed_file(db, file_id)
    file_rows = _file_rows(db, target)
    chunks = db.get_chunks_by_file_id(file_id)
    embeddings = _embedding_rows(db)
    assert embeddings

    # The size exceeds the signed INTEGER column range, not the Python bind range.
    with pytest.raises(duckdb.ConversionException, match="INT32"):
        _record_binary_skip(db, target, size=2**31)

    assert _file_rows(db, target) == file_rows
    assert db.get_chunks_by_file_id(file_id) == chunks
    assert _embedding_rows(db) == embeddings

    _record_binary_skip(db, target)
    (row,) = _file_rows(db, target)
    assert row["skip_reason"] == "binary_file"
    assert db.get_chunks_by_file_id(file_id) == []
    assert _embedding_rows(db) == []


@pytest.mark.asyncio
async def test_skip_record_can_be_rolled_back_by_its_transaction_owner(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.json"
    file_id = await _index_config(services, target, "old_content")
    _embed_file(db, file_id)
    file_rows = _file_rows(db, target)
    chunks = db.get_chunks_by_file_id(file_id)
    embeddings = _embedding_rows(db)

    db.begin_transaction()
    try:
        _record_binary_skip(db, target)
        (row,) = _file_rows(db, target)
        assert row["skip_reason"] == "binary_file"
        assert db.get_chunks_by_file_id(file_id) == []
        assert _embedding_rows(db) == []
    finally:
        db.rollback_transaction()

    assert _file_rows(db, target) == file_rows
    assert db.get_chunks_by_file_id(file_id) == chunks
    assert _embedding_rows(db) == embeddings


@pytest.mark.asyncio
async def test_busy_skip_record_propagates_and_can_be_retried(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.json"
    file_id = await _index_config(services, target, "old_content")
    _embed_file(db, file_id)
    _write_config(target, "x" * 2048)

    coordinator = services.indexing_coordinator
    db.set_rust_pipeline_in_progress(True)
    try:
        with pytest.raises(DatabaseTemporarilyUnavailableError):
            await coordinator.process_file(target, skip_embeddings=True)
    finally:
        db.set_rust_pipeline_in_progress(False)

    assert db.get_chunks_by_file_id(file_id)
    result = await coordinator.process_file(target, skip_embeddings=True)

    assert result["status"] == "skipped"
    (row,) = _file_rows(db, target)
    assert row["skip_reason"] == "large_config_file"
    assert db.get_chunks_by_file_id(file_id) == []
    assert _embedding_rows(db) == []


@pytest.mark.asyncio
async def test_other_skip_record_error_warns_and_returns_skipped(
    services: DatabaseServices, db: DuckDBProvider, tmp_path: Path
) -> None:
    target = tmp_path / "settings.json"
    await _index_config(services, target, "old_content")
    file_rows = _file_rows(db, target)
    _write_config(target, "x" * 2048)
    db.execute_query("DROP TABLE chunks")

    warnings = StringIO()
    sink = logger.add(warnings, level="WARNING")
    try:
        result = await services.indexing_coordinator.process_file(
            target, skip_embeddings=True
        )
    finally:
        logger.remove(sink)

    assert result["status"] == "skipped"
    assert result["reason"] == "large_config_file"
    assert "Failed to record skipped file in DB" in warnings.getvalue()
    assert _file_rows(db, target) == file_rows
