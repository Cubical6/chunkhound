"""Exercise embedding batch visibility, checkpointing, and crash recovery."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import duckdb
import pytest

from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb.schema_constants import HNSW_REBUILD_TABLE
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.embedding_batch_crash_writer import (
    CUSTOM_INDEX,
    DB_NAME,
    IP_INDEX,
    KILLED,
    LAST_VECTOR,
    MIDDLE_VECTOR,
    SNAPSHOT_NAME,
    embedding_rows,
    replace_index,
    write_chunks,
)
from tests.contracts.mock_embed import (
    MOCK_DIMS,
    MOCK_MODEL,
    MOCK_PROVIDER,
    MockEmbeddingProvider,
    embed_texts,
)
from tests.contracts.test_embedding_batch_hnsw_growth import (
    _CHANGED_VECTOR,
    _embedding,
    _journal_exists,
    _open_provider,
    _seed_live_index,
)
from tests.contracts.test_live_update_hnsw_delete import _write_chunk

_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    return tmp_path / DB_NAME


def _wal(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".wal")


def _backup(path: Path) -> Path:
    return _wal(path).with_suffix(".wal.corrupt")


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _writer_command(path: Path, scenario: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "tests.contracts.embedding_batch_crash_writer",
        scenario,
        str(path.parent),
    ]


def _crash_writer(path: Path, scenario: str) -> None:
    """Require the workload to reach its deliberate unclean exit."""
    try:
        result = subprocess.run(
            _writer_command(path, scenario),
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("Embedding crash writer did not exit within 120 seconds")
    assert result.returncode == KILLED, (
        f"Writer exited with {result.returncode}:\n{result.stderr}"
    )


def _run_writer(path: Path, scenario: str) -> list[dict[str, Any]]:
    """Return the writer's last committed view after an unclean exit."""
    _crash_writer(path, scenario)
    return json.loads((path.parent / SNAPSHOT_NAME).read_text(encoding="utf-8"))


def _assert_vector(
    db: DuckDBProvider, chunk: int, model: str, vector: list[float]
) -> None:
    # get_embedding_by_chunk_id can leave a transaction open and block checkpoints.
    (row,) = db.execute_query(
        "SELECT embedding FROM embeddings_3 "
        "WHERE chunk_id = ? AND provider = ? AND model = ?",
        [chunk, "test", model],
    )
    assert list(row["embedding"]) == vector


def _assert_search(db: DuckDBProvider, order: list[int]) -> None:
    hits, page = db.search_semantic(_CHANGED_VECTOR, "test", "search", page_size=10)
    assert [hit["chunk_id"] for hit in hits] == order
    assert page["total"] == len(order)


def _assert_index(db: DuckDBProvider, name: str, metric: str) -> None:
    indexes = db.get_existing_vector_indexes("embeddings_3")
    assert [(index["index_name"], index["metric"]) for index in indexes] == [
        (name, metric)
    ]


def _assert_journal(db: DuckDBProvider, name: str, table: str, metric: str) -> None:
    assert db.execute_query(f"SELECT * FROM {HNSW_REBUILD_TABLE}") == [
        {"index_name": name, "table_name": table, "metric": metric}
    ]


def _exercise_recovered_rows(db: DuckDBProvider, rows: list[dict[str, Any]]) -> None:
    """Check indexed lookups, stable upsert identities, and selective deletes."""
    search_rows = [row for row in rows if row["model"] == "search"]
    found = db.execute_query(
        "SELECT id, chunk_id, model, embedding FROM embeddings_3 "
        "WHERE provider = ? AND model = ? ORDER BY id",
        ["test", "search"],
    )
    assert [row | {"embedding": list(row["embedding"])} for row in found] == search_rows
    for row in search_rows:
        _assert_vector(db, row["chunk_id"], row["model"], row["embedding"])

    first, second, third = (row["chunk_id"] for row in search_rows)
    updates = {first: [0.0, 0.0, 1.0], second: [0.0, 1.0, 1.0]}
    assert db.insert_embeddings_batch(
        [_embedding(chunk, "search", vector) for chunk, vector in updates.items()]
    ) == len(updates)
    updated = rows.copy()
    for i, row in enumerate(rows):
        chunk = row["chunk_id"]
        if row["model"] == "search" and chunk in updates:
            updated[i] = row | {"embedding": updates[chunk]}
    assert embedding_rows(db) == updated

    db.delete_embeddings_by_chunk_id(third)
    assert embedding_rows(db) == [row for row in updated if row["chunk_id"] != third]


async def test_small_batches_are_searchable_without_checkpoint(db_path: Path) -> None:
    with _open_provider(db_path) as db:
        first, second, other = await write_chunks(db, db_path.parent)
        _seed_live_index(db, first)
        db.execute_query("CHECKPOINT")
        before = db_path.read_bytes()

        batch = [
            _embedding(first, "search"),
            _embedding(second, "search", MIDDLE_VECTOR),
            *[_embedding(other, f"new-{n}") for n in range(14)],
        ]
        assert db.insert_embeddings_batch(batch) == 16
        _assert_search(db, [second, first])
        replacement = _embedding(first, "search", _CHANGED_VECTOR)
        assert db.insert_embeddings_batch([replacement]) == 1

        assert db_path.read_bytes() == before
        assert _file_size(_wal(db_path)) > 0
        _assert_search(db, [first, second])
        for chunk, vector in ((first, _CHANGED_VECTOR), (second, MIDDLE_VECTOR)):
            row = db.get_embedding_by_chunk_id(chunk, "test", "search")
            assert row is not None, (chunk, "search")
            assert list(row.vector) == vector
        assert db.get_existing_embeddings([first, second, other], "test", "search") == {
            first,
            second,
        }


async def test_batches_reach_default_auto_checkpoint(db_path: Path) -> None:
    dims = 3072
    batch_size = 128
    max_rows = (24 * 1024**2) // (dims * 4)
    wal = _wal(db_path)
    with _open_provider(db_path) as db:
        coordinator = IndexingCoordinator(db, db_path.parent)
        chunk = await _write_chunk(coordinator, db, db_path.parent / "bulk.py", 0)
        db.execute_query("CHECKPOINT")
        prev_main, prev_wal = db_path.stat().st_size, _file_size(wal)
        for start in range(0, max_rows, batch_size):
            batch = [
                _embedding(
                    chunk, f"bulk-{row}", [float(row + col) for col in range(dims)]
                )
                for row in range(start, start + batch_size)
            ]
            assert db.insert_embeddings_batch(batch) == batch_size
            main_size, wal_size = db_path.stat().st_size, _file_size(wal)
            if wal_size < prev_wal and main_size > prev_main:
                return
            prev_main, prev_wal = main_size, wal_size
        pytest.fail(f"No automatic checkpoint after 24 MiB of vectors; WAL: {prev_wal}")


@pytest.mark.parametrize("scenario", ["replace_after_drop", "metric_lookup_fails_once"])
def test_committed_batches_survive_unclean_exit(db_path: Path, scenario: str) -> None:
    expected = _run_writer(db_path, scenario)
    first, second, third = (
        row["chunk_id"] for row in expected if row["model"] == "search"
    )
    wal = _wal(db_path)
    assert _file_size(wal) > 0
    before_main, before_wal = db_path.read_bytes(), wal.read_bytes()
    root = db_path.parent
    reader = DuckDBProvider(
        db_path=db_path,
        base_directory=root,
        config=DatabaseConfig(path=root, read_only=True),
    )
    reader.connect()
    try:
        assert embedding_rows(reader) == expected
        _assert_search(reader, [first, second, third])
    finally:
        reader.disconnect()
    assert db_path.read_bytes() == before_main
    assert wal.read_bytes() == before_wal

    with _open_provider(db_path) as db:
        assert not _backup(db_path).exists()
        assert embedding_rows(db) == expected
        _assert_vector(db, first, "search", _CHANGED_VECTOR)
        _assert_vector(db, third, "search", LAST_VECTOR)
        assert not db.get_existing_vector_indexes("embeddings_3")
        assert _journal_exists(db)
        _exercise_recovered_rows(db, expected)
        db.ensure_all_hnsw_indexes()
        _assert_index(db, "idx_hnsw_3", "cosine")
        assert not _journal_exists(db)


@pytest.mark.parametrize(
    "scenario", ["custom_metric", "blocked_journal", "unreadable_metric"]
)
def test_hnsw_settings_survive_unclean_exit(db_path: Path, scenario: str) -> None:
    expected = _run_writer(db_path, scenario)
    with _open_provider(db_path) as db:
        assert not _backup(db_path).exists()
        assert embedding_rows(db) == expected
        if scenario == "custom_metric":
            assert not db.get_existing_vector_indexes("embeddings_3")
            _assert_journal(db, CUSTOM_INDEX, "embeddings_3", "l2sq")
        elif scenario == "blocked_journal":
            _assert_index(db, "idx_hnsw_3", "cosine")
            _assert_journal(db, "IDX_HNSW_3", "EMBEDDINGS_3", "unsupported")
        else:
            _assert_index(db, IP_INDEX, "ip")
            assert not _journal_exists(db)

        _exercise_recovered_rows(db, expected)
        if scenario == "blocked_journal":
            return
        db.ensure_all_hnsw_indexes()
        if scenario == "custom_metric":
            _assert_index(db, CUSTOM_INDEX, "l2sq")
        else:
            _assert_index(db, IP_INDEX, "ip")
        assert not _journal_exists(db)


@pytest.mark.parametrize("age_hours", [0, 25], ids=["recent", "25-hours-old"])
async def test_damaged_wal_is_preserved_and_vectors_repaired_after_manual_move(
    db_path: Path, age_hours: int
) -> None:
    expected = _run_writer(db_path, "missing_embeddings")
    wal = _wal(db_path)
    assert _file_size(wal) > 0
    with wal.open("ab") as stream:
        stream.write(b"\xff" * 64)
    if age_hours:
        mtime = time.time() - age_hours * 3600
        os.utime(wal, (mtime, mtime))
    before_main, damaged = db_path.read_bytes(), wal.read_bytes()

    with pytest.raises(RuntimeError) as raised, _open_provider(db_path):
        pytest.fail("Opening a WAL that DuckDB cannot replay should fail")

    assert str(raised.value).startswith(
        "Check free memory, file permissions, disk space and DuckDB's temporary "
        "directory, then retry. If opening still fails, stop ChunkHound, move the "
        "WAL file aside, and scan again with `chunkhound index`. "
        "The WAL file was not changed."
    )
    assert str(wal) in str(raised.value)
    assert "`chunkhound index`" in str(raised.value)
    assert db_path.read_bytes() == before_main
    assert wal.read_bytes() == damaged
    assert not _backup(db_path).exists()
    wal.rename(wal.with_suffix(".wal.saved"))

    with _open_provider(db_path) as db:
        (kept,) = embedding_rows(db, MOCK_DIMS)
        kept_vector = pytest.approx(expected[0]["embedding"])
        assert kept == expected[0] | {"embedding": kept_vector}
        chunks = db.execute_query("SELECT id, code FROM chunks ORDER BY id")
        assert len(chunks) == 3
        assert [chunk["id"] for chunk in chunks] == [
            row["chunk_id"] for row in expected
        ]

        coordinator = IndexingCoordinator(db, db_path.parent, MockEmbeddingProvider())
        result = await coordinator.generate_missing_embeddings()
        assert result["status"] == "success" and result["generated"] == 2, result
        vectors = embed_texts([chunk["code"] for chunk in chunks])
        for chunk, vector in zip(chunks, vectors, strict=True):
            rows = db.execute_query(
                f"SELECT embedding FROM embeddings_{MOCK_DIMS} "
                "WHERE chunk_id = ? AND provider = ? AND model = ?",
                [chunk["id"], MOCK_PROVIDER, MOCK_MODEL],
            )
            assert len(rows) == 1, chunk["id"]
            assert rows[0]["embedding"] == pytest.approx(vector)


async def test_rejected_batch_rolls_back_vectors_but_defers_index(
    db_path: Path,
) -> None:
    with _open_provider(db_path) as db:
        first, second, third = await write_chunks(db, db_path.parent)
        assert (
            db.insert_embeddings_batch(
                [
                    _embedding(first, "search"),
                    _embedding(second, "search", MIDDLE_VECTOR),
                    _embedding(third, "search", LAST_VECTOR),
                ]
            )
            == 3
        )
        _seed_live_index(db, first)
        replace_index(db, CUSTOM_INDEX, "l2sq")
        db.execute_query("CHECKPOINT")
        before = embedding_rows(db)

        valid = _embedding(first, "search", _CHANGED_VECTOR)
        invalid = _embedding(second, "search", [1.0, 0.0]) | {"dims": 3}
        with pytest.raises(duckdb.ConversionException, match="length"):
            db.insert_embeddings_batch([valid, invalid], batch_size=1)

        assert embedding_rows(db) == before
        assert not db.get_existing_vector_indexes("embeddings_3")
        _assert_journal(db, CUSTOM_INDEX, "embeddings_3", "l2sq")
        _assert_search(db, [second, first, third])
        assert db.insert_embeddings_batch([valid]) == 1
        _assert_vector(db, first, "search", _CHANGED_VECTOR)
        _assert_search(db, [first, second, third])

        db.ensure_all_hnsw_indexes()
        _assert_index(db, CUSTOM_INDEX, "l2sq")
        assert not _journal_exists(db)
