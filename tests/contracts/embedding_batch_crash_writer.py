"""Leave committed embedding writes on disk without closing the writer."""

import argparse
import asyncio
import json
import os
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
from tests.contracts.mock_embed import MOCK_DIMS, MockEmbeddingProvider
from tests.contracts.test_embedding_batch_hnsw_growth import (
    _CHANGED_VECTOR,
    _embedding,
    _open_provider,
    _seed_live_index,
)
from tests.contracts.test_live_update_hnsw_delete import _write_chunk
from tests.test_duckdb_compaction import _fake_metric_pragma

DB_NAME = "embeddings.duckdb"
SNAPSHOT_NAME = "snapshot.json"
KILLED = 73
CUSTOM_INDEX = "custom_vectors"
IP_INDEX = "hnsw_test_seed_3_cosine"
MIDDLE_VECTOR = [1.0, 1.0, 0.0]
LAST_VECTOR = [-1.0, 1.0, 0.0]


def embedding_rows(db: DuckDBProvider, dims: int = 3) -> list[dict[str, Any]]:
    """Return the persisted identities and vectors in stable order."""
    rows = db.execute_query(
        f"SELECT id, chunk_id, model, embedding FROM embeddings_{dims} ORDER BY id"
    )
    return [row | {"embedding": list(row["embedding"])} for row in rows]


async def write_chunks(db: DuckDBProvider, root: Path) -> list[int]:
    """Store three searchable chunks and return their IDs in insertion order."""
    coordinator = IndexingCoordinator(db, root)
    return [
        await _write_chunk(coordinator, db, root / f"sample_{n}.py", n)
        for n in range(3)
    ]


def replace_index(db: DuckDBProvider, name: str, metric: str) -> None:
    """Replace the default live index with one whose settings can be checked later."""
    db.execute_query("DROP INDEX idx_hnsw_3")
    db.execute_query(
        f"CREATE INDEX {name} ON embeddings_3 USING HNSW (embedding) "
        f"WITH (metric = '{metric}')"
    )


async def _seed_search(db: DuckDBProvider, root: Path) -> list[int]:
    """Seed a searchable vector to replace and enough rows for a live index."""
    chunks = await write_chunks(db, root)
    assert db.insert_embeddings_batch([_embedding(chunks[0], "search")]) == 1
    _seed_live_index(db, chunks[0])
    return chunks


def _new_then_replace(db: DuckDBProvider, chunks: list[int]) -> None:
    """Commit new vectors, then mix another insert with a replacement."""
    first, second, third = chunks
    assert (
        db.insert_embeddings_batch(
            [_embedding(second, "search", MIDDLE_VECTOR), _embedding(third, "extra")]
        )
        == 2
    )
    assert (
        db.insert_embeddings_batch(
            [
                _embedding(third, "search", LAST_VECTOR),
                _embedding(first, "search", _CHANGED_VECTOR),
            ]
        )
        == 2
    )


async def replace_after_drop(db: DuckDBProvider, root: Path) -> None:
    """Defer a live index on one batch, then commit another batch to the WAL."""
    chunks = await _seed_search(db, root)
    db.execute_query("CHECKPOINT")
    _new_then_replace(db, chunks)


async def metric_lookup_fails_once(db: DuckDBProvider, root: Path) -> None:
    """Make the first metric query fail but let later queries run normally."""
    chunks = await _seed_search(db, root)
    db.execute_query("CHECKPOINT")
    with pytest.MonkeyPatch.context() as fault:
        extract = db._extract_hnsw_metric
        _fake_metric_pragma(db, fault)
        fail = db._extract_hnsw_metric

        def fail_once(conn: Any, name: str, **kwargs: Any) -> str:
            fault.setattr(db, "_extract_hnsw_metric", extract)
            return fail(conn, name, **kwargs)

        fault.setattr(db, "_extract_hnsw_metric", fail_once)
        _new_then_replace(db, chunks)


def _alternate_batches(db: DuckDBProvider, chunks: list[int]) -> None:
    """Commit alternating inserts and replacements against the same table."""
    first, second, third = chunks
    for batch in (
        [_embedding(second, "search", MIDDLE_VECTOR)],
        [_embedding(first, "search", _CHANGED_VECTOR)],
        [_embedding(third, "search", LAST_VECTOR), _embedding(third, "extra")],
        [_embedding(first, "search", [2.0, 0.0, 0.0])],
    ):
        assert db.insert_embeddings_batch(batch) == len(batch)


async def custom_metric(db: DuckDBProvider, root: Path) -> None:
    """Leave a non-default index descriptor pending across recovery."""
    chunks = await _seed_search(db, root)
    replace_index(db, CUSTOM_INDEX, "l2sq")
    db.execute_query("CHECKPOINT")
    _alternate_batches(db, chunks)


async def blocked_journal(db: DuckDBProvider, root: Path) -> None:
    """Keep the live index when the pending descriptor cannot be used."""
    chunks = await _seed_search(db, root)
    db.execute_query(f"CREATE TABLE {HNSW_REBUILD_TABLE} ({HNSW_REBUILD_COLUMNS})")
    db.execute_query(
        f"INSERT INTO {HNSW_REBUILD_TABLE} VALUES (?, ?, ?)",
        ["IDX_HNSW_3", "EMBEDDINGS_3", "unsupported"],
    )
    db.execute_query("CHECKPOINT")
    _alternate_batches(db, chunks)


async def unreadable_metric(db: DuckDBProvider, root: Path) -> None:
    """Keep a live non-default index whose metric cannot be read during writes."""
    chunks = await _seed_search(db, root)
    replace_index(db, IP_INDEX, "ip")
    db.execute_query("CHECKPOINT")
    with pytest.MonkeyPatch.context() as fault:
        _fake_metric_pragma(db, fault)
        _alternate_batches(db, chunks)


async def missing_embeddings(db: DuckDBProvider, root: Path) -> None:
    """Checkpoint the chunks but leave their most recent vectors in the WAL."""
    coordinator = IndexingCoordinator(db, root, MockEmbeddingProvider())
    await _write_chunk(coordinator, db, root / "kept.py", 0)
    result = await coordinator.generate_missing_embeddings()
    assert result["status"] == "success" and result["generated"] == 1, result
    db.execute_query("CHECKPOINT")
    for n in (1, 2):
        await _write_chunk(coordinator, db, root / f"missing_{n}.py", n)
    db.execute_query("CHECKPOINT")
    result = await coordinator.generate_missing_embeddings()
    assert result["status"] == "success" and result["generated"] == 2, result


def main() -> None:
    """Commit the selected workload and exit without running database cleanup."""
    scenarios = {
        scenario.__name__: scenario
        for scenario in (
            replace_after_drop,
            metric_lookup_fails_once,
            custom_metric,
            blocked_journal,
            unreadable_metric,
            missing_embeddings,
        )
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=scenarios)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()

    serial_executor.COMPACT_SAMPLE_INTERVAL = 0
    with _open_provider(args.root / DB_NAME) as db:
        asyncio.run(scenarios[args.scenario](db, args.root))
        dims = MOCK_DIMS if args.scenario == "missing_embeddings" else 3
        with (args.root / SNAPSHOT_NAME).open("w", encoding="utf-8") as snapshot:
            json.dump(embedding_rows(db, dims), snapshot)
        os._exit(KILLED)


if __name__ == "__main__":
    main()
