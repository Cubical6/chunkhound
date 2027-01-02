"""Verify embedding batches defer HNSW writes without losing data or index settings."""

import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb.schema_constants import (
    HNSW_REBUILD_COLUMNS,
    HNSW_REBUILD_TABLE,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.test_live_update_hnsw_delete import _write_chunk
from tests.test_duckdb_compaction import _fake_metric_pragma

_VECTOR = [0.0, 1.0, 0.0]
_CHANGED_VECTOR = [1.0, 0.0, 0.0]


@contextmanager
def _open_provider(path: Path) -> Iterator[DuckDBProvider]:
    """Keep the database open only for the lifetime of the scenario."""
    db = DuckDBProvider(db_path=path, base_directory=path.parent)
    db.connect()
    try:
        yield db
    finally:
        db.disconnect()


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[DuckDBProvider]:
    """Use a persisted database without sampled compaction masking growth."""
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    with _open_provider(tmp_path / "embeddings.duckdb") as provider:
        yield provider


@pytest.fixture
async def chunks(db: DuckDBProvider, tmp_path: Path) -> list[int]:
    """Create real chunks so semantic search can join to their source files."""
    coordinator = IndexingCoordinator(db, tmp_path)
    return [
        await _write_chunk(coordinator, db, tmp_path / f"sample_{n}.py", n)
        for n in range(3)
    ]


def _embedding(
    chunk_id: int, model: str, vector: list[float] | None = None
) -> dict[str, Any]:
    """Create a batch entry for a specific chunk and model."""
    if vector is None:
        vector = _VECTOR.copy()
    return {
        "chunk_id": chunk_id,
        "provider": "test",
        "model": model,
        "dims": len(vector),
        "embedding": vector,
    }


def _seed_live_index(db: DuckDBProvider, chunk_id: int) -> None:
    """Build a real index with enough vectors for DuckDB to persist it."""
    seed = [_embedding(chunk_id, f"seed-{n}") for n in range(32)]
    assert db.insert_embeddings_batch(seed) == len(seed)
    db.ensure_all_hnsw_indexes()
    assert db.get_existing_vector_indexes("embeddings_3")


def _journal_exists(db: DuckDBProvider) -> bool:
    """Tell whether rebuild metadata is still present in the database."""
    return bool(
        db.execute_query(
            "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
            [HNSW_REBUILD_TABLE],
        )
    )


def _used_blocks(db: DuckDBProvider) -> int:
    """Measure allocated blocks still in use, rather than total file capacity."""
    (row,) = db.execute_query("SELECT used_blocks FROM pragma_database_size()")
    return int(row["used_blocks"])


def test_batches_do_not_write_a_full_index_copy_each_checkpoint(
    db: DuckDBProvider, chunks: list[int]
) -> None:
    chunk_id = chunks[0]
    vector = [1.0] * 512
    assert db.insert_embeddings_batch([_embedding(chunk_id, "initial", vector)]) == 1
    db.execute_query("DROP INDEX IF EXISTS idx_hnsw_512")
    db.execute_query(
        """
        INSERT INTO embeddings_512 (chunk_id, provider, model, embedding)
        SELECT ?, 'test', 'seed-' || i,
               list_transform(range(512), j -> ((i + 13) * (j + 7)) % 65521)
                   ::FLOAT[512]
        FROM range(3000) AS seed(i)
        """,
        [chunk_id],
    )
    db.ensure_all_hnsw_indexes()
    assert db.get_existing_vector_indexes("embeddings_512")

    blocks = []
    for batch in range(12):
        payload = [
            _embedding(chunk_id, f"batch-{batch}-{n}", vector) for n in range(20)
        ]
        assert db.insert_embeddings_batch(payload) == len(payload)
        db.execute_query("CHECKPOINT")
        blocks.append(_used_blocks(db))

    # Allow normal table and catalog growth, but not eleven extra index copies.
    assert max(blocks) - blocks[0] < 120, blocks


def test_exact_search_and_row_ids_survive_batches_before_index_rebuild(
    db: DuckDBProvider, chunks: list[int]
) -> None:
    first, second, third = chunks
    _seed_live_index(db, first)
    vectors = {first: _VECTOR, second: [1.0, 1.0, 0.0], third: [-1.0, 1.0, 0.0]}
    assert db.insert_embeddings_batch(
        [_embedding(cid, "search", vector) for cid, vector in vectors.items()]
    ) == len(vectors)
    assert not db.get_existing_vector_indexes("embeddings_3")
    query = (
        "SELECT id, chunk_id, embedding FROM embeddings_3 "
        "WHERE provider = 'test' AND model = 'search'"
    )
    original_ids = {row["chunk_id"]: row["id"] for row in db.execute_query(query)}
    assert set(original_ids) == set(vectors)
    assert len(set(original_ids.values())) == len(vectors)

    for replacement in (None, _CHANGED_VECTOR):
        if replacement is not None:
            vectors[first] = replacement
            assert (
                db.insert_embeddings_batch([_embedding(first, "search", replacement)])
                == 1
            )
        rows = db.execute_query(query)
        assert len(rows) == len(vectors)
        assert {row["chunk_id"]: row["id"] for row in rows} == original_ids
        assert {row["chunk_id"]: list(row["embedding"]) for row in rows} == vectors

        scores = {
            cid: vector[0] / math.hypot(*vector) for cid, vector in vectors.items()
        }
        order = sorted(scores, key=scores.__getitem__, reverse=True)
        for offset in range(0, len(order), 2):
            hits, page = db.search_semantic(
                _CHANGED_VECTOR, "test", "search", page_size=2, offset=offset
            )
            expected = order[offset : offset + 2]
            assert [hit["chunk_id"] for hit in hits] == expected
            assert [hit["similarity"] for hit in hits] == pytest.approx(
                [scores[cid] for cid in expected]
            )
            assert page["total"] == len(vectors)
        assert not db.get_existing_vector_indexes("embeddings_3")


async def test_committed_batch_rebuilds_original_index_after_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    path = tmp_path / "embeddings.duckdb"
    with _open_provider(path) as db:
        coordinator = IndexingCoordinator(db, tmp_path)
        chunk_id = await _write_chunk(coordinator, db, tmp_path / "sample.py", 1)
        _seed_live_index(db, chunk_id)
        db.execute_query("DROP INDEX idx_hnsw_3")
        db.execute_query(
            "CREATE INDEX custom_vectors ON embeddings_3 USING HNSW (embedding) "
            "WITH (metric = 'l2sq')"
        )
        original = db.get_existing_vector_indexes("embeddings_3")
        assert [(idx["index_name"], idx["metric"]) for idx in original] == [
            ("custom_vectors", "l2sq")
        ]
        assert db.insert_embeddings_batch([_embedding(chunk_id, "new")]) == 1
        assert not db.get_existing_vector_indexes("embeddings_3")

    with _open_provider(path) as db:
        assert not db.get_existing_vector_indexes("embeddings_3")
        assert db.execute_query(f"SELECT * FROM {HNSW_REBUILD_TABLE}") == [
            {
                "index_name": "custom_vectors",
                "table_name": "embeddings_3",
                "metric": "l2sq",
            }
        ]
        db.ensure_all_hnsw_indexes()
        assert db.get_existing_vector_indexes("embeddings_3") == original
        assert not _journal_exists(db)


def test_blocked_journal_keeps_live_index_during_batch(
    db: DuckDBProvider, chunks: list[int]
) -> None:
    chunk_id = chunks[0]
    _seed_live_index(db, chunk_id)
    original = db.get_existing_vector_indexes("embeddings_3")
    db.execute_query(f"CREATE TABLE {HNSW_REBUILD_TABLE} ({HNSW_REBUILD_COLUMNS})")
    db.execute_query(
        f"INSERT INTO {HNSW_REBUILD_TABLE} VALUES (?, ?, ?)",
        ["IDX_HNSW_3", "EMBEDDINGS_3", "unsupported"],
    )
    journal = db.execute_query(f"SELECT * FROM {HNSW_REBUILD_TABLE}")

    assert db.insert_embeddings_batch([_embedding(chunk_id, "new")]) == 1
    assert db.get_existing_vector_indexes("embeddings_3") == original
    assert db.execute_query(f"SELECT * FROM {HNSW_REBUILD_TABLE}") == journal
    assert db.execute_query("SELECT count(*) AS total FROM embeddings_3") == [
        {"total": 33}
    ]


def test_unreadable_metric_keeps_live_index_during_batch(
    db: DuckDBProvider, chunks: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    chunk_id = chunks[0]
    _seed_live_index(db, chunk_id)
    db.execute_query("DROP INDEX idx_hnsw_3")
    # The name deliberately encodes a different metric from the live index.
    db.execute_query(
        "CREATE INDEX hnsw_test_seed_3_cosine ON embeddings_3 USING HNSW (embedding) "
        "WITH (metric = 'ip')"
    )
    original = db.get_existing_vector_indexes("embeddings_3")
    assert original[0]["metric"] == "ip"

    with monkeypatch.context() as fault:
        _fake_metric_pragma(db, fault)
        assert db.insert_embeddings_batch([_embedding(chunk_id, "new")]) == 1

    assert db.get_existing_vector_indexes("embeddings_3") == original
    assert not _journal_exists(db)
    assert db.execute_query("SELECT count(*) AS total FROM embeddings_3") == [
        {"total": 33}
    ]


def test_outer_rollback_restores_index_journal_and_vectors(
    db: DuckDBProvider, chunks: list[int]
) -> None:
    chunk_id = chunks[0]
    _seed_live_index(db, chunk_id)
    original = db.get_existing_vector_indexes("embeddings_3")
    query = "SELECT id, chunk_id, model, embedding FROM embeddings_3 ORDER BY id"
    rows_before = db.execute_query(query)
    assert not _journal_exists(db)

    db.begin_transaction()
    try:
        assert (
            db.insert_embeddings_batch(
                [
                    _embedding(chunk_id, "seed-0", _CHANGED_VECTOR),
                    _embedding(chunk_id, "new"),
                ]
            )
            == 2
        )
        assert not db.get_existing_vector_indexes("embeddings_3")
        assert _journal_exists(db)
        rows_during = db.execute_query(query)
        assert len(rows_during) == len(rows_before) + 1
        updated = next(row for row in rows_during if row["model"] == "seed-0")
        assert list(updated["embedding"]) == _CHANGED_VECTOR
    finally:
        db.rollback_transaction()

    assert db.get_existing_vector_indexes("embeddings_3") == original
    assert not _journal_exists(db)
    assert db.execute_query(query) == rows_before
