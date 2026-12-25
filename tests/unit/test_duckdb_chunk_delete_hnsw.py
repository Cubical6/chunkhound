import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from loguru import logger

from chunkhound.core.exceptions import DatabaseError
from chunkhound.core.models import Embedding
from chunkhound.providers.database.duckdb.schema_constants import (
    HNSW_REBUILD_COLUMNS,
    HNSW_REBUILD_TABLE,
)
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator


def _get_hnsw_index_names(provider: DuckDBProvider) -> list[str]:
    rows = provider.execute_query(
        """
        SELECT index_name
        FROM duckdb_indexes()
        WHERE table_name = 'embeddings_3'
          AND (index_name LIKE 'hnsw_%' OR index_name LIKE 'idx_hnsw_%')
        ORDER BY index_name
        """,
        [],
    )
    return [row["index_name"] for row in rows]


def _seed_embeddings(provider: DuckDBProvider, chunk_ids: list[int]) -> None:
    for index, chunk_id in enumerate(chunk_ids):
        provider.insert_embedding(
            Embedding(
                chunk_id=chunk_id,
                provider="test",
                model="mini",
                dims=3,
                vector=[float(index), float(index) + 0.1, float(index) + 0.2],
            )
        )


def _batch_insert_embeddings(
    provider: DuckDBProvider, chunk_ids: list[int], seed: float = 0.0
) -> int:
    payload = []
    for index, chunk_id in enumerate(chunk_ids):
        payload.append(
            {
                "chunk_id": chunk_id,
                "provider": "test",
                "model": "mini",
                "embedding": [
                    float(seed),
                    float(index) + 0.1,
                    float(seed + index) + 0.2,
                ],
                "dims": 3,
            }
        )
    return provider.insert_embeddings_batch(payload)


def _journal_descriptors(provider: DuckDBProvider) -> list[dict[str, Any]]:
    """Read the descriptors pending rebuild in stable order."""
    return provider.execute_query(
        f"SELECT index_name, table_name, metric FROM {HNSW_REBUILD_TABLE} "
        "ORDER BY index_name"
    )


def _journal_exists(provider: DuckDBProvider) -> bool:
    """Report whether a rebuild journal is present."""
    return bool(
        provider.execute_query(
            "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
            [HNSW_REBUILD_TABLE],
        )
    )


def test_process_file_defers_hnsw_rebuild_for_modified_chunk_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pytest.importorskip("duckdb")

    provider = DuckDBProvider(db_path=tmp_path / "db.duckdb", base_directory=tmp_path)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, tmp_path)

        test_file = tmp_path / "modified.py"
        test_file.write_text(
            "def keep():\n"
            "    return 1\n\n"
            "def replace_me():\n"
            "    return 2\n"
        )

        initial_result = asyncio.run(
            coordinator.process_file(test_file, skip_embeddings=True)
        )
        assert initial_result["status"] == "success"

        initial_chunks = provider.get_chunks_by_file_id(
            initial_result["file_id"], as_model=False
        )
        assert initial_chunks
        initial_chunk_ids = [int(chunk["id"]) for chunk in initial_chunks]
        _seed_embeddings(provider, initial_chunk_ids)
        provider.ensure_all_hnsw_indexes()
        provider.create_vector_index("test", "mini", 3, metric="l2sq")
        initial_indexes = _get_hnsw_index_names(provider)
        expected_journal = [
            {"index_name": name, "table_name": "embeddings_3", "metric": metric}
            for name, metric in [
                ("hnsw_test_mini_3_l2sq", "l2sq"),
                ("idx_hnsw_3", "cosine"),
            ]
        ]
        assert initial_indexes == [row["index_name"] for row in expected_journal]

        guard_labels: list[str] = []
        original_guard = provider._executor_run_hnsw_guarded_mutation

        def _record_guard(
            conn,
            state,
            mutation_label,
            mutation_func,
            *,
            optimize_for_bulk=False,
            transactional=True,
            rollback_func=None,
        ):
            guard_labels.append(mutation_label)
            return original_guard(
                conn,
                state,
                mutation_label,
                mutation_func,
                optimize_for_bulk=optimize_for_bulk,
                transactional=transactional,
                rollback_func=rollback_func,
            )

        monkeypatch.setattr(
            provider, "_executor_run_hnsw_guarded_mutation", _record_guard
        )

        test_file.write_text(
            "def keep():\n"
            "    return 1\n\n"
            "def replaced():\n"
            "    return 3\n"
        )

        updated_result = asyncio.run(
            coordinator.process_file(test_file, skip_embeddings=True)
        )
        assert updated_result["status"] == "success"
        assert not any(
            label.startswith("delete_chunks_batch(") for label in guard_labels
        ), guard_labels
        assert not _get_hnsw_index_names(provider)
        assert _journal_descriptors(provider) == expected_journal
        assert provider.execute_query(
            "SELECT COUNT(*) AS count FROM chunks WHERE id IN (?, ?)",
            initial_chunk_ids,
        )[0]["count"] == 0
        assert provider.execute_query(
            "SELECT COUNT(*) AS count FROM embeddings_3 WHERE chunk_id IN (?, ?)",
            initial_chunk_ids,
        )[0]["count"] == 0

        provider.ensure_all_hnsw_indexes()
        assert not _get_hnsw_index_names(provider)
        assert _journal_descriptors(provider) == expected_journal

        updated_chunks = provider.get_chunks_by_file_id(
            updated_result["file_id"], as_model=False
        )
        updated_chunk_ids = [int(chunk["id"]) for chunk in updated_chunks]
        assert len(updated_chunk_ids) == 2
        assert _batch_insert_embeddings(provider, updated_chunk_ids, seed=10.0) == 2

        embedding_count = provider.execute_query(
            "SELECT COUNT(*) AS count FROM embeddings_3",
            [],
        )
        assert embedding_count[0]["count"] == len(updated_chunk_ids)
        assert not _get_hnsw_index_names(provider)
        provider.execute_query(
            "INSERT INTO embeddings_3 (chunk_id, provider, model, embedding) "
            "SELECT ?, 'test', 'extra-' || n, [0.1, 0.2, 0.3] FROM range(30) r(n)",
            [updated_chunk_ids[0]],
        )
        provider.ensure_all_hnsw_indexes()
        assert _get_hnsw_index_names(provider) == initial_indexes
        assert not _journal_exists(provider)
        assert {
            index["index_name"]: index["metric"]
            for index in provider.get_existing_vector_indexes("embeddings_3")
        } == {row["index_name"]: row["metric"] for row in expected_journal}
    finally:
        provider.disconnect(skip_checkpoint=True)


def test_reindex_with_existing_hnsw_does_not_crash_connection(
    tmp_path: Path,
):
    """Regression test for issue #280: HNSW recreation must happen after COMMIT.

    Before the fix, _executor_run_hnsw_guarded_mutation would recreate the HNSW
    index inside the open transaction, triggering:
      BoundIndex::CreateDeltaIndex is not supported for this index type
    which fatally invalidates the DuckDB connection.

    This test exercises the full index → embed → re-index path without
    monkeypatching so any regression in commit ordering causes a real crash.
    """
    pytest.importorskip("duckdb")

    provider = DuckDBProvider(db_path=tmp_path / "db.duckdb", base_directory=tmp_path)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, tmp_path)

        test_file = tmp_path / "sample.py"
        test_file.write_text(
            "def alpha():\n"
            "    return 1\n\n"
            "def beta():\n"
            "    return 2\n"
        )

        first_result = asyncio.run(
            coordinator.process_file(test_file, skip_embeddings=True)
        )
        assert first_result["status"] == "success"

        first_chunk_ids = [
            int(c["id"])
            for c in provider.get_chunks_by_file_id(
                first_result["file_id"], as_model=False
            )
        ]
        _seed_embeddings(provider, first_chunk_ids)
        provider.ensure_all_hnsw_indexes()
        hnsw_indexes = _get_hnsw_index_names(provider)
        assert hnsw_indexes

        # Modify the file so re-indexing deletes old chunks while HNSW indexes exist.
        # Before the fix this triggered the CreateDeltaIndex assertion failure.
        test_file.write_text(
            "def alpha():\n"
            "    return 1\n\n"
            "def gamma():\n"
            "    return 3\n"
        )

        second_result = asyncio.run(
            coordinator.process_file(test_file, skip_embeddings=True)
        )
        assert second_result["status"] == "success"

        # Connection must still be usable — it would be dead if CreateDeltaIndex fired.
        live_count = provider.execute_query(
            "SELECT COUNT(*) AS count FROM chunks", []
        )
        assert live_count[0]["count"] > 0

        expected_journal = [
            {"index_name": name, "table_name": "embeddings_3", "metric": "cosine"}
            for name in hnsw_indexes
        ]
        assert not _get_hnsw_index_names(provider)
        assert _journal_descriptors(provider) == expected_journal
        provider.ensure_all_hnsw_indexes()
        assert not _get_hnsw_index_names(provider)
        assert _journal_descriptors(provider) == expected_journal
    finally:
        provider.disconnect(skip_checkpoint=True)


def test_delete_chunks_batch_still_uses_hnsw_guard_outside_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    pytest.importorskip("duckdb")

    provider = DuckDBProvider(db_path=tmp_path / "db.duckdb", base_directory=tmp_path)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, tmp_path)

        test_file = tmp_path / "outside_guard.py"
        test_file.write_text(
            "def keep():\n"
            "    return 1\n\n"
            "def replace_me():\n"
            "    return 2\n"
        )

        result = asyncio.run(coordinator.process_file(test_file, skip_embeddings=True))
        stored_chunks = provider.get_chunks_by_file_id(
            result["file_id"], as_model=False
        )
        chunk_ids = [int(chunk["id"]) for chunk in stored_chunks]
        _seed_embeddings(provider, chunk_ids)
        provider.ensure_all_hnsw_indexes()
        assert _get_hnsw_index_names(provider)

        guard_labels: list[str] = []
        original_guard = provider._executor_run_hnsw_guarded_mutation

        def _record_guard(
            conn,
            state,
            mutation_label,
            mutation_func,
            *,
            optimize_for_bulk=False,
            transactional=True,
            rollback_func=None,
        ):
            guard_labels.append(mutation_label)
            return original_guard(
                conn,
                state,
                mutation_label,
                mutation_func,
                optimize_for_bulk=optimize_for_bulk,
                transactional=transactional,
                rollback_func=rollback_func,
            )

        monkeypatch.setattr(
            provider, "_executor_run_hnsw_guarded_mutation", _record_guard
        )

        provider.delete_chunks_batch(chunk_ids)

        assert any(
            label.startswith("delete_chunks_batch(") for label in guard_labels
        ), guard_labels
        assert provider.execute_query(
            "SELECT COUNT(*) AS count FROM embeddings_3",
            [],
        )[0]["count"] == 0
    finally:
        provider.disconnect(skip_checkpoint=True)


@pytest.fixture
def live_provider(tmp_path: Path) -> Iterator[DuckDBProvider]:
    """Provide a connected database for live saves."""
    provider = DuckDBProvider(db_path=tmp_path / "db.duckdb", base_directory=tmp_path)
    provider.connect()
    try:
        yield provider
    finally:
        provider.disconnect(skip_checkpoint=True)


@pytest.fixture
def hnsw_warnings() -> Iterator[list[str]]:
    """Capture warnings, including those from the database thread."""
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING")
    try:
        yield messages
    finally:
        logger.remove(sink)


def _save_sample(
    coordinator: IndexingCoordinator, path: Path, revision: int
) -> dict[str, Any]:
    """Write and index one revision of a sample file."""
    path.write_text(f"def sample():\n    return {revision}\n", encoding="utf-8")
    return asyncio.run(coordinator.process_file(path, skip_embeddings=True))


def _prepare_live_save(
    provider: DuckDBProvider, path: Path, *, embed: bool = True
) -> IndexingCoordinator:
    """Index the baseline revision for a subsequent replacement."""
    coordinator = IndexingCoordinator(provider, path.parent)
    result = _save_sample(coordinator, path, 1)
    assert result["status"] == "success", result
    if embed:
        chunks = provider.get_chunks_by_file_id(result["file_id"], as_model=False)
        chunk_ids = [int(chunk["id"]) for chunk in chunks]
        assert chunk_ids
        _seed_embeddings(provider, chunk_ids)
    return coordinator


def _seed_journal(
    provider: DuckDBProvider, index_name: str, table_name: str, metric: str
) -> None:
    """Create a pre-existing rebuild entry for a live save to preserve."""
    provider.execute_query(
        f"CREATE TABLE {HNSW_REBUILD_TABLE} ({HNSW_REBUILD_COLUMNS})"
    )
    provider.execute_query(
        f"INSERT INTO {HNSW_REBUILD_TABLE} VALUES (?, ?, ?)",
        [index_name, table_name, metric],
    )


def test_failed_live_save_rolls_back_index_journal_chunks_and_embeddings(
    live_provider: DuckDBProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "rollback.py"
    coordinator = _prepare_live_save(live_provider, path)
    live_provider.ensure_all_hnsw_indexes()
    original_indexes = live_provider.get_existing_vector_indexes("embeddings_3")
    assert original_indexes
    _seed_journal(live_provider, "unrelated_index", "embeddings_4", "l2sq")
    original_journal = _journal_descriptors(live_provider)
    original_chunks = live_provider.execute_query("SELECT * FROM chunks ORDER BY id")
    original_embeddings = live_provider.execute_query(
        "SELECT * FROM embeddings_3 ORDER BY id"
    )
    monkeypatch.setattr(
        live_provider,
        "_executor_insert_chunks_batch",
        Mock(side_effect=RuntimeError("injected replacement insert failure")),
    )

    result = _save_sample(coordinator, path, 2)

    assert result["status"] == "error", result
    assert any(
        "injected replacement insert failure" in error["error"]
        for error in result["errors"]
    )
    assert live_provider.get_existing_vector_indexes("embeddings_3") == original_indexes
    assert _journal_descriptors(live_provider) == original_journal
    assert (
        live_provider.execute_query("SELECT * FROM chunks ORDER BY id")
        == original_chunks
    )
    assert live_provider.execute_query(
        "SELECT * FROM embeddings_3 ORDER BY id"
    ) == original_embeddings


@pytest.mark.parametrize("journal_metric", [None, "l2sq"])
def test_live_save_drops_index_with_unreadable_metric(
    live_provider: DuckDBProvider,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hnsw_warnings: list[str],
    journal_metric: str | None,
) -> None:
    path = tmp_path / "unreadable_metric.py"
    coordinator = _prepare_live_save(live_provider, path)
    live_provider.ensure_all_hnsw_indexes()
    (index_name,) = _get_hnsw_index_names(live_provider)
    if journal_metric is not None:
        _seed_journal(live_provider, index_name, "embeddings_3", journal_metric)
    monkeypatch.setattr(
        live_provider,
        "_extract_hnsw_metric",
        Mock(
            side_effect=DatabaseError(operation="read HNSW metric", reason="unreadable")
        ),
    )

    result = _save_sample(coordinator, path, 2)

    assert result["status"] == "success", result
    assert not _get_hnsw_index_names(live_provider)
    assert _journal_descriptors(live_provider) == [
        {
            "index_name": index_name,
            "table_name": "embeddings_3",
            "metric": journal_metric or "cosine",
        }
    ]
    assert any(
        index_name in message and "metric" in message for message in hnsw_warnings
    )


@pytest.mark.parametrize(
    ("table_name", "metric"),
    [("embeddings_4", "cosine"), ("embeddings_3", "unsupported")],
    ids=["different-table", "unsupported-metric"],
)
def test_live_save_drops_index_despite_conflicting_journal_row(
    live_provider: DuckDBProvider,
    tmp_path: Path,
    hnsw_warnings: list[str],
    table_name: str,
    metric: str,
) -> None:
    path = tmp_path / "conflicting_journal.py"
    coordinator = _prepare_live_save(live_provider, path)
    live_provider.ensure_all_hnsw_indexes()
    (index_name,) = _get_hnsw_index_names(live_provider)
    _seed_journal(live_provider, index_name, table_name, metric)
    original_journal = _journal_descriptors(live_provider)

    result = _save_sample(coordinator, path, 2)

    assert result["status"] == "success", result
    assert not _get_hnsw_index_names(live_provider)
    assert _journal_descriptors(live_provider) == original_journal
    assert any(index_name in message for message in hnsw_warnings)


def test_live_save_keeps_index_for_embedding_table_without_matching_rows(
    live_provider: DuckDBProvider, tmp_path: Path
) -> None:
    path = tmp_path / "affected.py"
    coordinator = _prepare_live_save(live_provider, path)
    live_provider.ensure_all_hnsw_indexes()
    (index_name,) = _get_hnsw_index_names(live_provider)
    other = _save_sample(coordinator, tmp_path / "unaffected.py", 1)
    assert other["status"] == "success", other
    (other_chunk,) = live_provider.get_chunks_by_file_id(
        other["file_id"], as_model=False
    )
    live_provider.insert_embedding(
        Embedding(
            chunk_id=other_chunk["id"],
            provider="test",
            model="mini",
            dims=4,
            vector=[0.1, 0.2, 0.3, 0.4],
        )
    )
    unaffected_indexes = live_provider.get_existing_vector_indexes("embeddings_4")
    assert unaffected_indexes

    result = _save_sample(coordinator, path, 2)

    assert result["status"] == "success", result
    assert not _get_hnsw_index_names(live_provider)
    assert live_provider.get_existing_vector_indexes() == unaffected_indexes
    assert _journal_descriptors(live_provider) == [
        {"index_name": index_name, "table_name": "embeddings_3", "metric": "cosine"}
    ]


def test_live_save_without_embedding_deletes_does_not_touch_indexes_or_journal(
    live_provider: DuckDBProvider, tmp_path: Path
) -> None:
    path = tmp_path / "without_embeddings.py"
    coordinator = _prepare_live_save(live_provider, path, embed=False)
    live_provider.create_vector_index("test", "mini", 3)
    original_indexes = live_provider.get_existing_vector_indexes()
    assert original_indexes
    original_chunks = live_provider.execute_query("SELECT id FROM chunks")
    assert original_chunks
    assert not _journal_exists(live_provider)

    result = _save_sample(coordinator, path, 2)

    assert result["status"] == "success", result
    assert live_provider.execute_query("SELECT id FROM chunks") != original_chunks
    assert live_provider.get_existing_vector_indexes() == original_indexes
    assert not _journal_exists(live_provider)


def test_fresh_small_embedding_table_gets_index_immediately(
    live_provider: DuckDBProvider, tmp_path: Path
) -> None:
    _prepare_live_save(live_provider, tmp_path / "fresh.py")
    assert live_provider.execute_query("SELECT count(*) AS n FROM embeddings_3") == [
        {"n": 1}
    ]
    live_provider.create_vector_index("test", "mini", 3, metric="l2sq")
    assert _get_hnsw_index_names(live_provider) == [
        "hnsw_test_mini_3_l2sq",
        "idx_hnsw_3",
    ]
    assert not _journal_exists(live_provider)


def test_semantic_search_does_not_index_a_table_with_too_few_non_null_vectors(
    live_provider: DuckDBProvider, tmp_path: Path
) -> None:
    _prepare_live_save(live_provider, tmp_path / "null_vectors.py")
    live_provider.execute_query("DROP INDEX idx_hnsw_3")
    (vector,) = live_provider.execute_query("SELECT chunk_id FROM embeddings_3")
    live_provider.execute_query(
        "INSERT INTO embeddings_3 (chunk_id, provider, model, embedding) "
        "SELECT ?, 'test', 'null-' || n, NULL FROM range(31) r(n)",
        [vector["chunk_id"]],
    )

    results, pagination = live_provider.search_semantic([0.0, 0.1, 0.2], "test", "mini")
    assert [row["chunk_id"] for row in results] == [vector["chunk_id"]]
    assert pagination["total"] == 1
    assert not _get_hnsw_index_names(live_provider)
    live_provider.ensure_all_hnsw_indexes()
    assert not _get_hnsw_index_names(live_provider)
    assert not _journal_exists(live_provider)

    live_provider.create_vector_index("test", "mini", 3, metric="l2sq")
    assert not _get_hnsw_index_names(live_provider)
    assert _journal_descriptors(live_provider) == [
        {
            "index_name": "hnsw_test_mini_3_l2sq",
            "table_name": "embeddings_3",
            "metric": "l2sq",
        }
    ]
