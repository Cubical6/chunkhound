"""Exercise repeated live saves against a real vector index in a killable process."""

import argparse
import asyncio
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb.schema_constants import HNSW_REBUILD_TABLE
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.mock_embed import MockEmbeddingProvider

_REPEATED_SAVES = 30
_CHILD_TIMEOUT_SECONDS = 120


async def _save_and_embed(
    coordinator: IndexingCoordinator,
    provider: DuckDBProvider,
    path: Path,
    functions: list[str],
    embedding_table: str,
    revision: int,
) -> None:
    """Verify that a changed file's chunks and vectors agree after a live save."""
    path.write_text("\n\n".join(functions), encoding="utf-8")
    result = await coordinator.process_file(path, skip_embeddings=True)
    assert result["status"] == "success" and result["chunks"] > 0, (revision, result)
    result = await coordinator.generate_missing_embeddings()
    assert result["status"] == "success", (revision, result)

    chunks = provider.execute_query("SELECT id FROM chunks ORDER BY id")
    embeddings = provider.execute_query(
        f"SELECT chunk_id AS id FROM {embedding_table} ORDER BY chunk_id"
    )
    assert chunks and embeddings == chunks, (revision, chunks, embeddings)
    print(f"Completed live save {revision}")


async def _exercise_live_saves(root: Path) -> None:
    """Verify saves both before and after the deferred vector index rebuild."""
    embedder = MockEmbeddingProvider()
    embedding_table = f"embeddings_{embedder.dims}"
    provider = DuckDBProvider(db_path=root / "db.duckdb", base_directory=root)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, root, embedding_provider=embedder)
        path = root / "live.py"
        functions = [
            f"def fn_{n}(a, b):\n    total = a * {n} + b\n    return total - {n}\n"
            for n in range(40)
        ]
        await _save_and_embed(
            coordinator, provider, path, functions, embedding_table, 0
        )
        provider.ensure_all_hnsw_indexes()
        original_indexes = provider.get_existing_vector_indexes(embedding_table)
        assert original_indexes, "The initial save must create a real HNSW index"

        for revision in range(1, _REPEATED_SAVES + 1):
            if revision % 2:
                functions.reverse()
            else:
                functions.append(functions.pop(0))
            await _save_and_embed(
                coordinator, provider, path, functions, embedding_table, revision
            )

        assert not provider.get_existing_vector_indexes(embedding_table)
        provider.ensure_all_hnsw_indexes()
        assert provider.get_existing_vector_indexes(embedding_table) == original_indexes
        assert not provider.execute_query(
            "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
            [HNSW_REBUILD_TABLE],
        )

        functions.reverse()
        await _save_and_embed(
            coordinator, provider, path, functions, embedding_table, _REPEATED_SAVES + 1
        )
    finally:
        provider.disconnect(skip_checkpoint=True)


async def _write_chunk(
    coordinator: IndexingCoordinator,
    provider: DuckDBProvider,
    path: Path,
    revision: int,
) -> int:
    """Store a file revision and return its sole parsed chunk."""
    path.write_text(f"def sample():\n    return {revision}\n", encoding="utf-8")
    result = await coordinator.process_file(path, skip_embeddings=True)
    assert result["status"] == "success", result
    (chunk,) = provider.get_chunks_by_file_id(result["file_id"], as_model=False)
    return int(chunk["id"])


def _vector_batch(chunk_id: int, models: range) -> list[dict[str, Any]]:
    """Supply distinct embedding identities that all belong to a real chunk."""
    return [
        {
            "chunk_id": chunk_id,
            "provider": "test",
            "model": f"model-{n}",
            "embedding": [0.1, 0.2, float(n)],
            "dims": 3,
        }
        for n in models
    ]


async def _exercise_sparse_rebuild(root: Path, deletion: str, survivors: int) -> None:
    """Verify that embedding writes survive a deferred rebuild after a delete."""
    provider = DuckDBProvider(db_path=root / "db.duckdb", base_directory=root)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, root)
        target = root / "target.py"
        target_chunk = await _write_chunk(coordinator, provider, target, 1)
        kept_chunk = await _write_chunk(coordinator, provider, root / "kept.py", 3)
        kept = _vector_batch(kept_chunk, range(survivors))
        provider.create_vector_index("test", "custom", 3, metric="l2sq")
        provider.execute_query("DROP INDEX idx_hnsw_3")
        original = provider.get_existing_vector_indexes("embeddings_3")
        assert [(idx["index_name"], idx["metric"]) for idx in original] == [
            ("hnsw_test_custom_3_l2sq", "l2sq")
        ]
        assert (
            provider.insert_embeddings_batch(
                kept + _vector_batch(target_chunk, range(survivors, 48))
            )
            == 48
        )

        if deletion == "live":
            new_chunk = await _write_chunk(coordinator, provider, target, 2)
            assert new_chunk != target_chunk
            provider.ensure_all_hnsw_indexes()
        else:
            assert provider.delete_file_completely(target.name)
            new_chunk = kept_chunk

        assert not provider.get_existing_vector_indexes("embeddings_3")
        assert provider.execute_query(f"SELECT * FROM {HNSW_REBUILD_TABLE}") == [
            {
                "index_name": "hnsw_test_custom_3_l2sq",
                "table_name": "embeddings_3",
                "metric": "l2sq",
            }
        ]
        first = _vector_batch(new_chunk, range(48, 64))
        second = _vector_batch(new_chunk, range(64, 81))
        assert provider.insert_embeddings_batch(first) == len(first)
        assert provider.insert_embeddings_batch(second) == len(second)
        stored = provider.execute_query("SELECT chunk_id, model FROM embeddings_3")
        assert len(stored) == survivors + len(first) + len(second)
        assert {(row["chunk_id"], row["model"]) for row in stored} == {
            (row["chunk_id"], row["model"]) for row in kept + first + second
        }

        provider.ensure_all_hnsw_indexes()
        assert provider.get_existing_vector_indexes("embeddings_3") == original
        assert not provider.execute_query(
            "SELECT table_name FROM information_schema.tables WHERE table_name = ?",
            [HNSW_REBUILD_TABLE],
        )
    finally:
        provider.disconnect(skip_checkpoint=True)


def _run_child(root: Path, *args: str) -> None:
    """Isolate native crashes and hangs from the test worker."""
    try:
        result = subprocess.run(
            [sys.executable, "-u", "-m", __name__, str(root), *args],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            check=False,
            timeout=_CHILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        stdout = (error.stdout or b"").decode("utf-8", errors="replace")
        stderr = (error.stderr or b"").decode("utf-8", errors="replace")
        pytest.fail(
            f"Live saves did not finish within {_CHILD_TIMEOUT_SECONDS} s."
            f"\nChild stdout:\n{stdout}\nChild stderr:\n{stderr}"
        )
    assert result.returncode == 0, (
        f"Live-save child exited with {result.returncode}."
        f"\nChild stdout:\n{result.stdout.decode('utf-8', errors='replace')}"
        f"\nChild stderr:\n{result.stderr.decode('utf-8', errors='replace')}"
    )


@pytest.mark.xdist_group(name="native_ext_fs_mutation")
def test_repeated_live_saves_finish_with_current_embeddings(tmp_path: Path) -> None:
    _run_child(tmp_path)


@pytest.mark.xdist_group(name="native_ext_fs_mutation")
@pytest.mark.parametrize("deletion", ["live", "file"])
@pytest.mark.parametrize("survivors", [0, 5])
def test_sparse_hnsw_rebuild_waits_until_inserts_are_safe(
    tmp_path: Path, deletion: str, survivors: int
) -> None:
    _run_child(tmp_path, "--deletion", deletion, "--survivors", str(survivors))


def main() -> None:
    """Run the requested regression scenario in the subprocess."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--deletion", choices=["live", "file"])
    parser.add_argument("--survivors", type=int, choices=[0, 5], default=0)
    args = parser.parse_args()
    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    if args.deletion:
        # Random compaction removes deleted rows, which makes an early rebuild safe.
        serial_executor.COMPACT_SAMPLE_INTERVAL = 0
        asyncio.run(_exercise_sparse_rebuild(args.root, args.deletion, args.survivors))
    else:
        asyncio.run(_exercise_live_saves(args.root))


if __name__ == "__main__":
    main()
