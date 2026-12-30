"""Check forced upgrades of indexes made before Drupal PHP recognition."""

from pathlib import Path

import duckdb
import pytest

from chunkhound import pipeline_bridge
from chunkhound.core.config.config import Config
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator

_FUNCTION = "function render_footer($title) {\n  return strtoupper($title);\n}"
_FOOTER = "<p>The archive footer lists searchable notes from the previous release.</p>"
_UNKNOWN = "Unknown file type"

type _FileRow = tuple[str, str | None, str | None]
type _ChunkRow = tuple[str, str, str, str, str, int, int]
type _IndexRows = tuple[list[_FileRow], list[_ChunkRow]]


def _legacy_parse_batch(
    file_paths: list[str],
    _parse_config: object,
    *,
    index_unknown_files: bool,
    **_kwargs: object,
) -> list[tuple[str, list[dict], str | None, str | None]]:
    """Treat every fixture file as unrecognized, as older releases did."""
    if not index_unknown_files:
        return [("", [], None, _UNKNOWN) for _ in file_paths]
    return [
        ("text", pipeline_bridge._parse_admitted_file(path, "text", True), None, None)
        for path in file_paths
    ]


async def _scan(
    root: Path,
    db_path: Path,
    *,
    index_unknown_files: bool,
    force_reindex: bool = False,
) -> None:
    """Run the directory indexer with the same settings as a CLI scan."""
    admission = (
        {"index_unknown_files": True}
        if index_unknown_files
        else {"include": ["**/*.module", "**/*.inc"]}
    )
    config = Config(
        target_dir=root,
        database={"provider": "duckdb", "path": db_path},
        indexing={**admission, "force_reindex": force_reindex},
        embeddings_disabled=True,
    )
    provider = DuckDBProvider(db_path, base_directory=root)
    provider.connect()
    try:
        coordinator = IndexingCoordinator(provider, base_directory=root, config=config)
        result = await coordinator.process_directory(
            root, patterns=config.indexing.include
        )
    finally:
        provider.disconnect()
    assert result["status"] == "success", result
    assert result["errors"] == 0, result


def _read_index(db_path: Path) -> _IndexRows:
    """Read file and chunk rows without database-local IDs or timestamps."""
    with duckdb.connect(str(db_path), read_only=True) as conn:
        files = conn.execute(
            "SELECT path, language, skip_reason FROM files ORDER BY path"
        ).fetchall()
        chunks = conn.execute(
            """
            SELECT f.path, c.chunk_type, c.symbol, c.language, c.code,
                   c.start_line, c.end_line
            FROM chunks c JOIN files f ON f.id = c.file_id
            ORDER BY f.path, c.start_line, c.end_line, c.chunk_type, c.symbol,
                     c.language, c.code
            """
        ).fetchall()
    return files, chunks


@pytest.mark.parametrize(
    "index_unknown_files", [False, True], ids=["include", "index-unknown-files"]
)
async def test_force_reindex_upgrades_legacy_drupal_rows_to_match_a_fresh_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index_unknown_files: bool
) -> None:
    root = tmp_path.resolve() / "project"
    root.mkdir()
    old_db = root.parent / "old.db"
    fresh_db = root.parent / "fresh.db"
    (root / "demo.module").write_text(f"<?php\n\n{_FUNCTION}\n", encoding="utf-8")
    (root / "mixed.inc").write_text(
        f"<?php\n\n{_FUNCTION}\n\n?>\n\n{_FOOTER}\n", encoding="utf-8"
    )
    (root / "late.inc").write_text(
        f"{_FOOTER}\n\n<?php\n\n{_FUNCTION}\n", encoding="utf-8"
    )
    late_text = [
        ("late.inc", "paragraph", "paragraph_1", "text", _FOOTER, 1, 1),
        ("late.inc", "paragraph", "paragraph_5", "text", _FUNCTION, 5, 7),
    ]
    mixed_footer = ("mixed.inc", "paragraph", "paragraph_9", "text", _FOOTER, 9, 9)
    old_language, old_skip = ("text", None) if index_unknown_files else (None, _UNKNOWN)
    expected_old_files = [
        ("demo.module", old_language, old_skip),
        ("late.inc", old_language, old_skip),
        ("mixed.inc", old_language, old_skip),
    ]
    expected_old_chunks = []
    if index_unknown_files:
        expected_old_chunks = [
            ("demo.module", "paragraph", "paragraph_3", "text", _FUNCTION, 3, 5),
            *late_text,
            ("mixed.inc", "paragraph", "paragraph_3", "text", _FUNCTION, 3, 5),
            mixed_footer,
        ]

    with monkeypatch.context() as legacy:
        legacy.setattr(pipeline_bridge, "parse_batch_callback", _legacy_parse_batch)
        await _scan(root, old_db, index_unknown_files=index_unknown_files)

    old_rows = _read_index(old_db)
    assert old_rows == (expected_old_files, expected_old_chunks)

    await _scan(root, old_db, index_unknown_files=index_unknown_files)

    assert _read_index(old_db) == old_rows

    # Restore the legacy schema index before the forced scan opens the database.
    with duckdb.connect(str(old_db)) as conn:
        conn.execute("CREATE INDEX idx_files_language ON files(language)")

    await _scan(
        root, old_db, index_unknown_files=index_unknown_files, force_reindex=True
    )
    await _scan(root, fresh_db, index_unknown_files=index_unknown_files)

    expected_files = [
        ("demo.module", "php", None),
        ("late.inc", old_language, old_skip),
        ("mixed.inc", "php", None),
    ]
    expected_chunks = [
        ("demo.module", "function", "render_footer", "php", _FUNCTION, 3, 5),
        *(late_text if index_unknown_files else []),
        ("mixed.inc", "function", "render_footer", "php", _FUNCTION, 3, 5),
        *([mixed_footer] if index_unknown_files else []),
    ]
    forced_rows = _read_index(old_db)
    assert forced_rows == _read_index(fresh_db)
    assert forced_rows == (expected_files, expected_chunks)
