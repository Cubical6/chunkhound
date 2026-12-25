"""Live updates preserve legacy rows and reuse vectors for compatible moves."""

import asyncio
import json
import os
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import Mock

import pytest

from chunkhound.core.models.chunk import Chunk
from chunkhound.core.types.common import ChunkId
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.chunk_cache_service import ChunkCacheService
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.mock_embed import MOCK_DIMS, MockEmbeddingProvider


class _Index:
    """A single-file index with a deterministic, observable embedding provider."""

    def __init__(self, path: Path) -> None:
        self.db = DuckDBProvider(path, base_directory=path.parent)
        self.db.connect()
        provider = MockEmbeddingProvider()
        self.provider = Mock(
            spec=provider,
            wraps=provider,
            model=provider.model,
            dims=provider.dims,
            base_url=provider.base_url,
        )
        self.provider.name = provider.name
        self.coordinator = IndexingCoordinator(self.db, path.parent, self.provider)

    async def update(
        self, path: Path, *, skip: bool = False, embedding_error: str | None = None
    ) -> dict[str, Any]:
        """Apply an edit and verify its embedding outcome."""
        self.provider.reset_mock()
        result = await self.coordinator.process_file(path, skip_embeddings=skip)
        assert result["status"] == "success", result
        assert result["embedding_error"] == embedding_error, result
        if skip:
            self.provider.embed.assert_not_called()
            self.provider.embed_batch.assert_not_called()
        return result

    async def index_like_rust(self, path: Path) -> list[dict[str, Any]]:
        """Seed raw-code vectors, then clear metadata and return the original rows."""
        await self.update(path, skip=True)
        repair = await self.coordinator.generate_missing_embeddings()
        rows = self.rows()
        assert rows and repair["generated"] == len(rows), repair
        assert all(row["embedding"] for row in rows)
        self.db.execute_query("UPDATE chunks SET metadata = NULL")
        return rows

    def rows(self) -> list[dict[str, Any]]:
        """Read stored chunk values and their vectors in file order."""
        return self.db.execute_query(
            f"""
            SELECT c.* EXCLUDE (created_at, updated_at), e.embedding
            FROM chunks c LEFT JOIN embeddings_{MOCK_DIMS} e ON e.chunk_id = c.id
            ORDER BY start_line, start_byte, end_line, end_byte,
                     c.code, symbol, chunk_type, language, metadata
            """,
            [],
        )

    def assert_matches(self, fresh: _Index, *, vectors: bool = True) -> None:
        """Compare all persisted chunk values apart from identity and timestamps."""
        excluded = {"id", "file_id"} if vectors else {"id", "file_id", "embedding"}

        def comparable(index: _Index) -> list[dict[str, Any]]:
            """Compare source associations by path across independent indexes."""
            paths = {
                row["id"]: row["path"]
                for row in index.db.execute_query("SELECT id, path FROM files")
            }
            return [
                {
                    **{key: value for key, value in row.items() if key not in excluded},
                    "file_path": paths[row["file_id"]],
                }
                for row in index.rows()
            ]

        assert comparable(self) == comparable(fresh)


@pytest.fixture
def indexes(tmp_path: Path) -> Iterator[tuple[_Index, _Index]]:
    """Provide independent live and fresh indexes of the same source path."""
    live = _Index(tmp_path / "live.duckdb")
    fresh = _Index(tmp_path / "fresh.duckdb")
    try:
        yield live, fresh
    finally:
        fresh.db.disconnect()
        live.db.disconnect()


@pytest.mark.asyncio
async def test_moved_php_rows_refresh_namespace_metadata(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, fresh = indexes
    path = tmp_path / "app.php"
    code = "namespace App {\nfunction loadItem() { return 'item'; }\n}\n"
    path.write_text("<?php\n" + code)
    await live.update(path)
    before = live.rows()

    edited = "<?php\n\n\n" + code
    path.write_text(edited)
    await live.update(path, skip=True)
    await fresh.update(path)
    live.assert_matches(fresh)
    after = live.rows()
    assert before and all(row["embedding"] for row in before)
    assert {row["id"]: row["embedding"] for row in before} == {
        row["id"]: row["embedding"] for row in after
    }
    scopes = [json.loads(row["metadata"] or "{}") for row in after]
    assert {
        scope["php_namespace_scope"]
        for scope in scopes
        if "php_namespace_scope" in scope
    } == {edited.index("namespace")}


@pytest.mark.asyncio
async def test_moved_bash_comments_refresh_line_symbols(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, fresh = indexes
    path = tmp_path / "run.sh"
    code = "# print a diagnostic message when starting the build\n\necho building\n"
    path.write_text(code)
    await live.update(path)
    comment = next(row for row in live.rows() if row["symbol"] == "comment_line_1")
    assert comment["embedding"]

    path.write_text("\n\n" + code)
    await live.update(path, skip=True)
    await fresh.update(path)
    live.assert_matches(fresh)
    moved = next(row for row in live.rows() if row["symbol"] == "comment_line_3")
    assert (moved["id"], moved["embedding"]) == (comment["id"], comment["embedding"])


@pytest.mark.asyncio
async def test_inserted_haskell_duplicate_is_the_only_unembedded_row(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, fresh = indexes
    path = tmp_path / "Items.hs"
    note = "-- repeated note\n\n"
    head = "module Items where\n\nitem0 :: Int\nitem0 = 0\n\n" + note
    head += "extra :: Int\nextra = 9\n\n"
    tail = "\n" * 6 + "item1 :: Int\nitem1 = 1\n\n" + note
    tail += "item2 :: Int\nitem2 = 2\n\n" + note
    path.write_text(head + tail)
    await live.update(path)
    before = live.rows()
    assert sum(row["code"].strip() == note.strip() for row in before) == 3
    assert all(row["embedding"] for row in before)

    path.write_text(head + note + tail)
    await live.update(path, skip=True)
    await fresh.update(path)
    live.assert_matches(fresh, vectors=False)
    after = live.rows()
    assert [row["code"].strip() for row in after if not row["embedding"]] == [
        note.strip()
    ]
    assert {row["id"]: row["embedding"] for row in before} == {
        row["id"]: row["embedding"] for row in after if row["embedding"]
    }


def _makefile_rule(target: str = "install") -> str:
    """Build a rule with multiple continuations and stable recipe boundaries."""
    recipes = "".join(
        f"\tcp assets/file{i:03}.dat $(DESTDIR)/share/data/\n" for i in range(90)
    )
    return f"{target}:\n{recipes}"


@pytest.mark.parametrize("name", ["Makefile", "settings.py"])
@pytest.mark.parametrize("at_top", [False, True], ids=["later-edit", "prepend"])
@pytest.mark.asyncio
async def test_rust_like_rows_keep_vectors_and_refresh_columns(
    tmp_path: Path, indexes: tuple[_Index, _Index], name: str, at_top: bool
) -> None:
    live, fresh = indexes
    path = tmp_path / name
    if name == "Makefile":
        before_text = _makefile_rule() + "\nclean:\n\t@echo old\n"
        later_edit = before_text.replace("echo old", "echo new")
        later_changed_chunks = 2  # The clean and namespace chunks overlap the edit.
    else:
        gap = "\n" * 6
        before_text = gap.join(
            [
                "MAX_RETRIES = 3\nTIMEOUT = 40\n",
                "def retry():\n    return MAX_RETRIES\n",
                "def timeout():\n    return TIMEOUT\n",
            ]
        )
        later_edit = before_text + gap + "def run():\n    return retry()\n"
        later_changed_chunks = 1  # The file-spanning variable chunk overlaps the edit.
    path.write_text(before_text)
    before = await live.index_like_rust(path)
    metadata = [json.loads(row["metadata"] or "{}") for row in before]
    if name == "Makefile":
        assert (
            sum(
                data.get("rule_target") == "install:" and "install:" not in row["code"]
                for row, data in zip(before, metadata, strict=True)
            )
            >= 2
        )
    else:
        assert any(data.get("constants") for data in metadata)

    path.write_text("\n" + before_text if at_top else later_edit)
    await live.update(path, skip=True)
    await fresh.update(path)
    live.assert_matches(fresh, vectors=False)

    def key(row: dict[str, Any]) -> tuple[object, ...]:
        """Include position only when the edit should leave it unchanged."""
        if at_top:
            return (row["code"],)
        return (
            row["code"],
            row["start_line"],
            row["end_line"],
            row["start_byte"],
            row["end_byte"],
        )

    old = {key(row): (row["id"], row["embedding"]) for row in before}
    survivors = {
        key(row): (row["id"], row["embedding"])
        for row in live.rows()
        if key(row) in old
    }
    changed_chunks = 0 if at_top else later_changed_chunks
    assert len(survivors) == len(before) - changed_chunks
    assert survivors == {row_key: old[row_key] for row_key in survivors}
    assert (await live.update(path, skip=True))["chunks"] == 0


@pytest.mark.asyncio
async def test_renamed_makefile_target_invalidates_continuation_vectors(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, fresh = indexes
    path = tmp_path / "Makefile"
    path.write_text(_makefile_rule())
    await live.update(path)
    before = live.rows()
    assert len(before) > 1 and all(row["embedding"] for row in before)

    path.write_text(_makefile_rule("ship"))
    await live.update(path, skip=True)
    after = live.rows()
    old_code = {row["code"] for row in before}
    continuations = [row for row in after if row["code"] in old_code]
    assert len(continuations) >= 2
    assert all(
        json.loads(row["metadata"])["rule_target"] == "ship:" for row in continuations
    )
    assert all(row["embedding"] is None for row in after)
    assert {row["id"] for row in before}.isdisjoint(row["id"] for row in after)

    assert (await live.coordinator.generate_missing_embeddings())["generated"] == len(
        after
    )
    await fresh.update(path, skip=True)
    assert (await fresh.coordinator.generate_missing_embeddings())["generated"] == len(
        after
    )
    live.assert_matches(fresh)


@pytest.mark.asyncio
async def test_equal_length_target_rename_keeps_stale_rows_until_they_move(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, _ = indexes
    path = tmp_path / "Makefile"
    path.write_text(_makefile_rule())
    await live.update(path)
    before = {row["code"]: row for row in live.rows() if "install:" not in row["code"]}
    assert len(before) >= 2 and all(row["embedding"] for row in before.values())

    renamed = _makefile_rule("publish")
    path.write_text(renamed)
    await live.update(path, skip=True)
    assert {row["code"]: row for row in live.rows() if row["code"] in before} == before

    path.write_text("\n" + renamed)
    await live.update(path, skip=True)
    continuations = [row for row in live.rows() if row["code"] in before]
    assert len(continuations) == len(before)
    for row in continuations:
        assert row["embedding"] is None
        assert row["id"] != before[row["code"]]["id"]
        assert json.loads(row["metadata"])["rule_target"] == "publish:"


@pytest.mark.asyncio
async def test_moved_text_with_changed_indentation_loses_old_vector(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, _ = indexes
    path = tmp_path / "notes.txt"
    paragraph = "Indentation changes the raw input even when the words are identical."
    path.write_text(paragraph)
    [before] = await live.index_like_rust(path)
    assert before["code"] == paragraph and before["start_line"] == 1

    path.write_text("\n    " + paragraph)
    await live.update(path, skip=True)
    [after] = live.rows()
    assert after["code"] == "    " + paragraph and after["start_line"] == 2
    assert after["id"] != before["id"] and after["embedding"] is None


@pytest.fixture
def oversized_code(monkeypatch: pytest.MonkeyPatch) -> str:
    """Expose oversized parser output with a separate optional trailing chunk."""
    code = "\n".join(f"value_{i} = compute_value({i})" for i in range(100))

    def parse_oversized(
        file_path: str, language: str, _detect_embedded_sql: bool
    ) -> list[dict[str, Any]]:
        """Supply unsplit parser output while keeping positions from disk."""
        text = Path(file_path).read_text()
        start = text.index(code) + 1  # Only newlines precede the oversized code.
        end = start + code.count("\n")
        chunks = [
            {
                "symbol": "large",
                "chunk_type": "block",
                "language": language,
                "file_path": file_path,
                "code": code,
                "start_line": start,
                "end_line": end,
            }
        ]
        trailing = text[start - 1 + len(code) :].strip()
        if trailing:
            chunks.append(
                {
                    **chunks[0],
                    "symbol": "flag",
                    "code": trailing,
                    "start_line": end + 2,
                    "end_line": end + 2,
                }
            )
        return chunks

    monkeypatch.setattr(
        "chunkhound.pipeline_bridge._parse_admitted_file", parse_oversized
    )
    return code


@pytest.mark.asyncio
async def test_emergency_split_parts_keep_vectors_when_moved(
    tmp_path: Path, indexes: tuple[_Index, _Index], oversized_code: str
) -> None:
    live, fresh = indexes
    path = tmp_path / "large.py"
    path.write_text(oversized_code)
    await live.update(path)
    before = live.rows()
    assert len(before) > 1 and all(row["embedding"] for row in before)

    path.write_text("\n\n" + oversized_code)
    result = await live.update(path, skip=True)
    assert result["chunks"] == len(before)
    await fresh.update(path)
    live.assert_matches(fresh)
    assert [(row["id"], row["embedding"]) for row in live.rows()] == [
        (row["id"], row["embedding"]) for row in before
    ]


@pytest.mark.asyncio
async def test_unmoved_oversized_rust_row_stays_unsplit(
    tmp_path: Path,
    indexes: tuple[_Index, _Index],
    oversized_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live, _ = indexes
    path = tmp_path / "large.py"
    path.write_text(oversized_code + "\n\nflag = 1")
    with monkeypatch.context() as first_index:
        first_index.setattr(
            live.coordinator, "_validate_chunk_sizes", lambda rows: rows
        )
        [before, flag] = await live.index_like_rust(path)
    assert before["code"] == oversized_code and flag["code"] == "flag = 1"

    path.write_text(oversized_code + "\n\nflag = 2")
    await live.update(path, skip=True)
    [after, flag] = live.rows()
    assert after == before
    assert flag["code"] == "flag = 2" and flag["embedding"] is None


def test_legacy_duplicate_reserves_last_row_before_matching_exact_values() -> None:
    first = Chunk.from_dict(
        {
            "symbol": "exact",
            "chunk_type": "block",
            "language": "python",
            "file_id": 1,
            "code": "flag = 1",
            "start_line": 1,
            "end_line": 1,
        }
    ).with_id(ChunkId(1))
    last = replace(first, id=ChunkId(2), symbol="legacy")
    incoming = replace(first, id=None)

    diff = ChunkCacheService().diff_chunks([incoming], [first, last])

    assert diff.moved == [incoming.with_id(ChunkId(2))]
    assert diff.deleted == [first]
    assert not diff.unchanged and not diff.added


def test_moved_duplicates_pair_in_file_order_with_missing_byte_offsets() -> None:
    def row(line: int, start_byte: int | None, chunk_id: int | None = None) -> Chunk:
        return Chunk.from_dict(
            {
                "id": chunk_id,
                "symbol": "flag",
                "chunk_type": "block",
                "language": "python",
                "file_id": 1,
                "code": "flag = 1",
                "start_line": line,
                "end_line": line,
                "start_byte": start_byte,
            }
        )

    first, last = row(3, 30, 1), row(3, None, 2)
    early, late = row(8, 80), row(8, None)

    diff = ChunkCacheService().diff_chunks([late, early], [last, first])

    assert diff.moved == [early.with_id(ChunkId(1)), late.with_id(ChunkId(2))]
    assert not diff.unchanged and not diff.added and not diff.deleted


@pytest.mark.asyncio
async def test_move_only_direct_update_counts_writes_and_embeds_only_missing(
    tmp_path: Path, indexes: tuple[_Index, _Index]
) -> None:
    live, fresh = indexes
    path = tmp_path / "helpers.ts"
    present = "export function sum(x: number) { return x + 1; }\n"
    missing = "export function diff(x: number) { return x - 1; }\n"
    path.write_text(present)
    await live.update(path)
    code = present + "\n" * 6 + missing
    path.write_text(code)
    await live.update(path, skip=True)
    before = live.rows()
    assert [bool(row["embedding"]) for row in before] == [True, False]

    path.write_text("\n" + code)
    result = await live.update(path)
    assert result["chunks"] == 2
    assert result["embeddings_generated"] == 1
    live.provider.embed_batch.assert_awaited_once()
    (texts,) = live.provider.embed_batch.call_args.args
    assert len(texts) == 1 and "function diff(" in texts[0]
    assert [row["id"] for row in live.rows()] == [row["id"] for row in before]
    await fresh.update(path)
    live.assert_matches(fresh)


@pytest.mark.asyncio
async def test_embedding_lookup_failure_does_not_skip_inserted_rows(
    tmp_path: Path, indexes: tuple[_Index, _Index], monkeypatch: pytest.MonkeyPatch
) -> None:
    live, _ = indexes
    path = tmp_path / "helpers.ts"
    moved = "export function sum(x: number) { return x + 1; }\n"
    inserted = "export function diff(x: number) { return x - 1; }\n"
    path.write_text(moved)
    await live.update(path, skip=True)
    lookup = Mock(side_effect=RuntimeError("lookup failed"))
    monkeypatch.setattr(live.db, "get_existing_embeddings", lookup)

    path.write_text("\n" + moved + "\n" * 6 + inserted)
    result = await live.update(path, embedding_error="lookup failed")

    lookup.assert_called_once()
    assert result["chunks"] == 2 and result["embeddings_generated"] == 1
    [moved_row, inserted_row] = live.rows()
    assert "function sum(" in moved_row["code"] and moved_row["embedding"] is None
    assert "function diff(" in inserted_row["code"] and inserted_row["embedding"]


async def _cancel_during_store(
    index: _Index, path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Cancel the caller while a database write is paused at a chosen point."""
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = Event()
    timeout = 10
    original = getattr(index.db, operation)

    def pause(*args: Any, **kwargs: Any) -> Any:
        """Hold the database worker until the caller observes cancellation."""
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2 * timeout), "Database worker was not released"
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(index.db, operation, pause)
        task = asyncio.create_task(index.coordinator.process_file(path))
        try:
            await asyncio.wait_for(started.wait(), timeout=timeout)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("already_indexed", [True, False], ids=["edit", "new"])
async def test_cancel_during_insert_rolls_back_file_write(
    tmp_path: Path,
    indexes: tuple[_Index, _Index],
    monkeypatch: pytest.MonkeyPatch,
    already_indexed: bool,
) -> None:
    live, fresh = indexes
    path = tmp_path / "helpers.ts"
    before_rows: list[dict[str, Any]] = []
    if already_indexed:
        path.write_text("export function sum(x: number) { return x + 1; }\n")
        stat = path.stat()
        os.utime(path, (stat.st_atime, stat.st_mtime - 10))
        await live.update(path)
        before_rows = live.rows()
        assert before_rows and all(row["embedding"] for row in before_rows)
    before_files = live.db.execute_query("SELECT * FROM files")
    assert bool(before_files) == already_indexed

    path.write_text("export function subtract(x: number) { return x - 123; }\n")
    # Cancelling a second edit shows the first rollback let the next store own
    # its transaction. A stale active flag could otherwise let a retry autocommit.
    for _ in range(2 if already_indexed else 1):
        await _cancel_during_store(
            live, path, monkeypatch, "_executor_insert_chunks_batch"
        )

        # These reads queue behind the released write on the single database thread.
        assert live.db.execute_query("SELECT * FROM files") == before_files
        if already_indexed:
            assert live.rows() == before_rows
        else:
            assert live.db.execute_query("SELECT * FROM chunks") == []

    await live.update(path)
    await fresh.update(path)
    fresh_rows = fresh.rows()
    assert fresh_rows and all(row["embedding"] for row in fresh_rows)
    live.assert_matches(fresh)


@pytest.mark.asyncio
async def test_cancel_during_commit_leaves_chunks_repairable(
    tmp_path: Path, indexes: tuple[_Index, _Index], monkeypatch: pytest.MonkeyPatch
) -> None:
    live, fresh = indexes
    path = tmp_path / "helpers.ts"
    path.write_text("export function sum(x: number) { return x + 1; }\n")
    await live.update(path)
    before = live.rows()
    assert before and all(row["embedding"] for row in before)

    path.write_text(
        "export function subtract(x: number) { return x - 123; }\n"
        "export function double(x: number) { return x * 2; }\n"
    )
    await _cancel_during_store(live, path, monkeypatch, "_executor_commit_transaction")

    # The read queues behind commit, but the cancelled caller never embedded.
    committed = live.rows()
    assert committed and all(row["embedding"] is None for row in committed)
    repair = await live.coordinator.generate_missing_embeddings()
    assert repair["generated"] == len(committed), repair
    assert all(row["embedding"] for row in live.rows())

    await fresh.update(path)
    # Repair embeds raw code; normal indexing includes a contextual header.
    live.assert_matches(fresh, vectors=False)
