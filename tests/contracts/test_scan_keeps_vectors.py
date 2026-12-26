"""Directory scans without a provider keep vectors only for compatible chunks."""

import json
from dataclasses import dataclass
from pathlib import Path

import duckdb
import pytest

from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from tests.contracts.mock_embed import MOCK_DIMS, MockEmbeddingProvider
from tests.contracts.pipeline_harness import index_with_rust


@dataclass(frozen=True)
class _Chunk:
    """Persisted chunk identity, positions, and semantic search data."""

    id: int
    code: str
    start_line: int
    end_line: int
    metadata: str | None
    vector: tuple[float, ...] | None


def _chunks(db_dir: Path) -> list[_Chunk]:
    """Read chunk rows and verify their vector table has no orphan rows."""
    with duckdb.connect(str(db_dir / "chunks.db")) as conn:
        rows = conn.execute(
            f"""
            SELECT c.id, c.code, c.start_line, c.end_line, c.metadata, e.embedding
            FROM chunks c LEFT JOIN embeddings_{MOCK_DIMS} e ON e.chunk_id = c.id
            ORDER BY c.start_line, c.id
            """
        ).fetchall()
        orphans = conn.execute(
            f"SELECT e.chunk_id FROM embeddings_{MOCK_DIMS} e "
            "WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.id = e.chunk_id)"
        ).fetchall()
        assert not orphans
    return [_Chunk(*row) for row in rows]


async def _live_update(source: Path, db_dir: Path) -> None:
    """Store a file and its contextual vectors through the live writer."""
    db_dir.mkdir(exist_ok=True)
    db = DuckDBProvider(db_dir / "chunks.db", base_directory=source.parent)
    db.connect()
    try:
        coordinator = IndexingCoordinator(db, source.parent, MockEmbeddingProvider())
        result = await coordinator.process_file(source)
        assert result["status"] == "success", result
        assert result["embeddings_generated"] > 0, result
    finally:
        db.disconnect()


@pytest.mark.parametrize(
    "live_edit", [False, True], ids=["bulk-only", "after-live-edit"]
)
@pytest.mark.asyncio
async def test_offline_scan_keeps_unchanged_vectors_at_new_lines(
    tmp_path: Path, live_edit: bool
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    db_dir = tmp_path / "db"
    source = project / "helpers.ts"
    sum_code = "export function sum(x: number) { return x + 1; }\n"
    diff_code = "export function diff(x: number) { return x - 1; }\n"
    gap = "\n" * 6
    source.write_text(sum_code + gap + diff_code)
    index_with_rust(project, db_dir)
    if live_edit:
        diff_code = diff_code.replace("- 1", "- 20")
        source.write_text(sum_code + gap + diff_code)
        await _live_update(source, db_dir)

    before = _chunks(db_dir)
    assert len(before) == 2 and all(row.vector for row in before)

    source.write_text("\n" + sum_code + gap + diff_code)
    result = index_with_rust(project, db_dir, skip_embeddings=True, incremental=True)
    after = _chunks(db_dir)

    assert result.files_processed == 1 and result.embeddings_generated == 0
    assert [row.code for row in after] == [row.code for row in before]
    for old, new in zip(before, after, strict=True):
        assert (new.id, new.vector) == (old.id, old.vector)
        assert (new.start_line, new.end_line) == (old.start_line + 1, old.end_line + 1)


def _rule(target: str, folder: str) -> str:
    """Create a rule long enough that some chunks omit the target text."""
    recipes = "".join(
        f"\tcp {folder}/file{i:03}.dat $(DESTDIR)/share/data/\n" for i in range(90)
    )
    return f"{target}:\n{recipes}"


@pytest.mark.asyncio
async def test_offline_scan_discards_live_recipe_vectors_after_target_rename(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    source = project / "Makefile"
    db_dir = tmp_path / "db"
    keep_rule = _rule("collect", "assets")
    source.write_text(keep_rule + "\n" + _rule("install", "images"))
    await _live_update(source, db_dir)
    before = _chunks(db_dir)
    # The splitter can merge adjacent rules, so some collect chunks also change.
    kept = [
        row
        for row in before
        if json.loads(row.metadata or "{}").get("rule_target") == "collect:"
        and "install:" not in row.code
    ]
    renamed = [
        row
        for row in before
        if json.loads(row.metadata or "{}").get("rule_target") == "install:"
    ]
    renamed_recipes = {row.code for row in renamed if "install:" not in row.code}
    assert len(kept) >= 2 and len(renamed_recipes) >= 2
    assert all(row.vector for row in before)

    source.write_text("\n" + keep_rule + "\n" + _rule("publish", "images"))
    result = index_with_rust(project, db_dir, skip_embeddings=True, incremental=True)
    after = _chunks(db_dir)

    assert result.files_processed == 1 and result.embeddings_generated == 0
    by_id = {row.id: row for row in after}
    for old in kept:
        new = by_id[old.id]
        assert (new.code, new.vector) == (old.code, old.vector)
        assert new.metadata == old.metadata
        assert (new.start_line, new.end_line) == (old.start_line + 1, old.end_line + 1)
    same_recipes = [row for row in after if row.code in renamed_recipes]
    assert {row.code for row in same_recipes} == renamed_recipes
    assert all(row.vector is None for row in same_recipes)
    assert {row.id for row in renamed}.isdisjoint(by_id)
