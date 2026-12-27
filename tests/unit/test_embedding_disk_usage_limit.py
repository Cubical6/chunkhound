"""Exercise the disk limit across real DuckDB writes and embedding requests."""

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.core.exceptions import DiskUsageLimitExceededError
from chunkhound.core.models import Chunk, File
from chunkhound.core.types.common import (
    ChunkType,
    FileId,
    FilePath,
    Language,
    LineNumber,
    Timestamp,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.directory_indexing_service import DirectoryIndexingService
from chunkhound.services.embedding_service import EmbeddingService
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.mock_embed import MockEmbeddingProvider, embed_texts

_MIB = 1024**2


class RecordingEmbeddingProvider(MockEmbeddingProvider):
    """Record each outbound embedding batch and return deterministic vectors."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return await super().embed(texts)

    async def embed_batch(
        self, texts: list[str], batch_size: int | None = None
    ) -> list[list[float]]:
        return await self.embed(texts)


@pytest.fixture
def indexed_db(tmp_path: Path) -> Iterator[tuple[DuckDBProvider, DatabaseConfig]]:
    """Open a real index whose cap can be changed without reconnecting."""
    path = tmp_path / "index.duckdb"
    config = DatabaseConfig(path=path, fragmentation_threshold_pct=None)
    db = DuckDBProvider(db_path=path, base_directory=tmp_path, config=config)
    db.connect()
    try:
        yield db, config
    finally:
        db.disconnect()


def _store_chunks(db: DuckDBProvider, count: int) -> dict[str, int]:
    """Index identifiable unembedded chunks without calling an embedding API."""
    file_id = db.insert_file(
        File(
            path=FilePath("items.py"),
            mtime=Timestamp(0.0),
            size_bytes=count * 32,
            language=Language.PYTHON,
        )
    )
    texts = [f"def item_{i}():\n    return {i}" for i in range(count)]
    chunk_ids = db.insert_chunks_batch(
        [
            Chunk(
                symbol=f"item_{i}",
                start_line=LineNumber(2 * i + 1),
                end_line=LineNumber(2 * i + 2),
                code=text,
                chunk_type=ChunkType.FUNCTION,
                file_id=FileId(file_id),
                language=Language.PYTHON,
            )
            for i, text in enumerate(texts)
        ]
    )
    return dict(zip(texts, chunk_ids, strict=True))


def _usage_mb(path: Path) -> float:
    """Measure the real file and sidecar to set an exact test boundary."""
    wal = path.with_name(f"{path.name}.wal")
    return (path.stat().st_size + (wal.stat().st_size if wal.exists() else 0)) / _MIB


def _assert_disk_limit_result(result: dict[str, Any], generated: int) -> None:
    """Check the public result includes the disk error and no failed chunk IDs."""
    assert result["status"] == "partial"
    assert result["generated"] == generated
    assert result["retryable"] == result["rejected"] == []
    error = DiskUsageLimitExceededError(result["current_size_mb"], result["limit_mb"])
    assert {key: result[key] for key in error.to_error_dict()} == error.to_error_dict()
    assert result["current_size_mb"] >= result["limit_mb"]


async def test_full_index_skips_embedding_api_and_remains_searchable(indexed_db):
    db, config = indexed_db
    chunks = _store_chunks(db, 3)
    config.max_disk_usage_mb = Path(db.db_path).stat().st_size / (2 * _MIB)
    provider = RecordingEmbeddingProvider()
    service = EmbeddingService(db, provider)

    result = await service.generate_missing_embeddings()

    _assert_disk_limit_result(result, generated=0)
    assert provider.calls == []
    assert (
        db.get_existing_embeddings(list(chunks.values()), provider.name, provider.model)
        == set()
    )
    hits, _ = db.search_regex("def item_")
    assert {hit["chunk_id"] for hit in hits} == set(chunks.values())


async def test_no_disk_limit_repairs_missing_embeddings(indexed_db):
    db, _ = indexed_db
    chunks = _store_chunks(db, 3)
    provider = RecordingEmbeddingProvider()

    result = await EmbeddingService(db, provider).generate_missing_embeddings()

    assert result["status"] == "success"
    assert result["generated"] == len(chunks)
    assert len(provider.calls) == 1
    assert db.get_existing_embeddings(
        list(chunks.values()), provider.name, provider.model
    ) == set(chunks.values())


def test_scan_and_embedding_write_count_wal_at_exact_limit(indexed_db):
    db, config = indexed_db
    (chunk_id,) = _store_chunks(db, 1).values()
    db.execute_query("CHECKPOINT")
    db.execute_query("SET checkpoint_threshold = '1GB'")
    db.execute_query("CREATE TABLE wal_probe AS SELECT 1 AS value")
    path = Path(db.db_path)
    config.max_disk_usage_mb = limit = _usage_mb(path)
    assert path.stat().st_size / _MIB < limit
    coordinator = IndexingCoordinator(db, db.get_base_directory(), config=config)

    scan_error = coordinator._check_disk_usage_limit()
    assert isinstance(scan_error, DiskUsageLimitExceededError)
    assert scan_error.current_size_mb == scan_error.limit_mb == limit
    payload = [
        {
            "chunk_id": chunk_id,
            "provider": "test",
            "model": "mini",
            "embedding": [1.0, 0.0, 0.0],
            "dims": 3,
        }
    ]
    with pytest.raises(DiskUsageLimitExceededError) as caught:
        db.insert_embeddings_batch(payload)
    assert caught.value.current_size_mb == caught.value.limit_mb == limit
    assert db.get_existing_embeddings([chunk_id], "test", "mini") == set()

    # A refused write must not leave the executor inside a transaction.
    db.begin_transaction()
    db.rollback_transaction()
    config.max_disk_usage_mb = limit + 1
    assert db.insert_embeddings_batch(payload) == 1
    assert db.get_existing_embeddings([chunk_id], "test", "mini") == {chunk_id}


async def test_concurrent_batches_stop_after_first_limit_error(indexed_db, monkeypatch):
    db, config = indexed_db
    chunks = _store_chunks(db, 10)
    provider = RecordingEmbeddingProvider()
    second_started, resume_second = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(provider, "get_max_documents_per_batch", lambda: 2)

    async def embed(texts: list[str]) -> list[list[float]]:
        provider.calls.append(texts)
        call = len(provider.calls)
        if call == 1:
            await second_started.wait()
        elif call == 2:
            second_started.set()
            await resume_second.wait()
            config.max_disk_usage_mb = None
        elif call == 3:
            # The cap is lowered while this batch is already in flight. The
            # second call resumes after the rejected write and lifts the cap.
            config.max_disk_usage_mb = _usage_mb(Path(db.db_path))
            resume_second.set()
        return embed_texts(texts)

    monkeypatch.setattr(provider, "embed", embed)
    service = EmbeddingService(db, provider, max_concurrent_batches=2)
    result = await asyncio.wait_for(service.generate_missing_embeddings(), timeout=10)

    _assert_disk_limit_result(result, generated=4)
    assert len(provider.calls) == 3
    assert db.get_existing_embeddings(
        list(chunks.values()), provider.name, provider.model
    ) == {chunks[text] for batch in provider.calls[:2] for text in batch}


async def test_token_split_keeps_vectors_stored_before_disk_limit(
    indexed_db, monkeypatch
):
    db, config = indexed_db
    chunks = _store_chunks(db, 8)
    provider = RecordingEmbeddingProvider()
    monkeypatch.setattr(provider, "get_max_documents_per_batch", lambda: 4)
    db.execute_query("CHECKPOINT")
    db.execute_query("SET checkpoint_threshold = '1GB'")
    path = Path(db.db_path)
    config.max_disk_usage_mb = _usage_mb(path) + 8

    async def embed(texts: list[str]) -> list[list[float]]:
        provider.calls.append(texts)
        if len(texts) == 4:
            raise ValueError("token limit")
        if len(provider.calls) == 3:
            # A concurrent database write consumes the remaining space while
            # the second half of the split is in flight.
            db.execute_query(
                "CREATE TABLE wal_growth AS "
                "SELECT md5(i::VARCHAR) AS payload FROM range(700000) AS t(i)"
            )
        return embed_texts(texts)

    monkeypatch.setattr(provider, "embed", embed)
    service = EmbeddingService(db, provider, max_concurrent_batches=1)
    result = await asyncio.wait_for(service.generate_missing_embeddings(), timeout=10)

    _assert_disk_limit_result(result, generated=2)
    original, first_half, second_half = provider.calls
    assert original == first_half + second_half
    assert db.get_existing_embeddings(
        list(chunks.values()), provider.name, provider.model
    ) == {chunks[text] for text in first_half}


async def test_file_index_reports_embedding_limit_without_embedding(indexed_db):
    db, config = indexed_db
    provider = RecordingEmbeddingProvider()
    # The standalone coordinator has no scan cap; the provider still has one.
    coordinator = IndexingCoordinator(db, db.get_base_directory(), provider)
    path = db.get_base_directory() / "example.py"
    path.write_text("def example():\n    return 42\n", encoding="utf-8")
    config.max_disk_usage_mb = 0

    result = await coordinator.process_file(path)

    assert result["status"] == "success"
    assert result["chunks"] > 0
    assert result["embeddings_generated"] == 0
    assert "Database disk usage limit exceeded" in result["embedding_error"]
    assert provider.calls == []


async def test_cli_embedding_pass_warns_once_at_disk_limit(indexed_db):
    db, database = indexed_db
    _store_chunks(db, 1)
    database.max_disk_usage_mb = 0
    root = db.get_base_directory()
    config = Config(database=database, target_dir=root)
    coordinator = IndexingCoordinator(
        db, root, RecordingEmbeddingProvider(), config=config
    )
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        result = await DirectoryIndexingService(
            coordinator, config
        )._generate_missing_embeddings([])
    finally:
        logger.remove(sink)

    _assert_disk_limit_result(result, generated=0)
    assert [line.strip() for line in warnings if "disk usage limit" in line] == [
        result["error"]
    ]
