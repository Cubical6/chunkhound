"""Default discovery and live admission for Drupal PHP files."""

from pathlib import Path
from typing import Any

import duckdb
import pytest
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import (
    DiscoveryResult,
    IndexingCoordinator,
)
from chunkhound.services.realtime.events import SimpleEventHandler

_DRUPAL_SUFFIXES = ("module", "install", "inc", "theme", "profile", "engine")


@pytest.mark.asyncio
async def test_default_index_finds_drupal_php_functions(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    for suffix in _DRUPAL_SUFFIXES:
        (root / f"demo.{suffix}").write_text(
            f"<?php\nfunction drupal_probe_{suffix}() {{\n    return 42;\n}}\n",
            encoding="utf-8",
        )
    (root / "registers.inc").write_text("BITS 64\nmov eax, 1\n", encoding="utf-8")
    (root / "setup.install").write_text(
        "#!/bin/sh\nprintf '%s\\n' '<?php'\n", encoding="utf-8"
    )
    db_path = tmp_path / "chunks.db"
    config = Config(
        target_dir=root,
        database={"provider": "duckdb", "path": db_path},
        embeddings_disabled=True,
    )
    provider = DuckDBProvider(db_path, base_directory=root)
    provider.connect()
    coordinator = IndexingCoordinator(provider, base_directory=root, config=config)

    try:
        result = await coordinator.process_directory(
            root,
            patterns=config.indexing.include,
            exclude_patterns=config.indexing.exclude,
        )
        # What: a literal function prefix. Why: query all six through regex search.
        # Example: "function drupal_probe_inc".
        hits, _ = await provider.search_regex_async(
            "function drupal_probe_", page_size=50
        )
    finally:
        provider.disconnect()

    assert result["status"] == "success"
    assert result["errors"] == 0
    assert {
        (hit["file_path"], hit["name"], hit["language"])
        for hit in hits
        if hit["chunk_type"] == "function"
    } == {
        (f"demo.{suffix}", f"drupal_probe_{suffix}", "php")
        for suffix in _DRUPAL_SUFFIXES
    }
    with duckdb.connect(str(db_path), read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT f.path, count(c.id)
            FROM files f LEFT JOIN chunks c ON c.file_id = f.id
            WHERE f.path IN ('registers.inc', 'setup.install')
            GROUP BY f.path
            ORDER BY f.path
            """
        ).fetchall()
    assert rows == [("registers.inc", 0), ("setup.install", 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["inc", "php"])
async def test_default_index_skips_non_utf8_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "retained.php").write_text(
        "<?php\nfunction retained() {}\n", encoding="utf-8"
    )
    obsolete = root / "obsolete.php"
    obsolete.write_text("<?php\nfunction obsolete() {}\n", encoding="utf-8")
    odd = root / f"latin1-\udce9.{suffix}"
    db_path = tmp_path / "chunks.db"
    config = Config(
        target_dir=root,
        database={"provider": "duckdb", "path": db_path},
        embeddings_disabled=True,
    )
    provider = DuckDBProvider(db_path, base_directory=root)
    coordinator = IndexingCoordinator(provider, base_directory=root, config=config)
    discover = coordinator._discover_files

    async def discover_with_odd_path(*args: Any, **kwargs: Any) -> DiscoveryResult:
        """Inject a name that the test filesystem may not be able to create."""
        files = await discover(*args, **kwargs)
        files.append(odd)
        return files

    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING", format="{message}")
    try:
        provider.connect()
        seeded = await coordinator.process_directory(
            root, patterns=config.indexing.include
        )
        assert seeded["status"] == "success"
        assert seeded["files_processed"] == 2
        obsolete.unlink()
        (root / "normal.php").write_text(
            "<?php\nfunction normal_probe() { return 1; }\n", encoding="utf-8"
        )
        monkeypatch.setattr(coordinator, "_discover_files", discover_with_odd_path)

        result = await coordinator.process_directory(
            root, patterns=config.indexing.include
        )

        # What: a literal function prefix. Why: verify it through regex search.
        # Example: "function normal_probe() { return 1; }".
        hits, _ = await provider.search_regex_async("function normal_probe")
        rows = provider.execute_query("SELECT path FROM files ORDER BY path", [])
    finally:
        logger.remove(sink)
        provider.disconnect()

    assert result["status"] == "success"
    assert result["errors"] == 1
    assert result["skipped_filtered"] == 0
    assert result["cleanup"]["deleted_files"] == 1
    assert [row["path"] for row in rows] == ["normal.php", "retained.php"]
    assert {hit["file_path"] for hit in hits} == {"normal.php"}
    # Strict encoding checks the warning at the same boundary as a UTF-8 sink.
    warning_bytes = "".join(warnings).encode("utf-8")
    assert f"latin1-\\udce9.{suffix}: path is not valid UTF-8".encode() in warning_bytes


@pytest.mark.parametrize("suffix", _DRUPAL_SUFFIXES)
@pytest.mark.parametrize(
    ("uppercase", "configured"),
    [
        pytest.param(False, True, id="default-config-lowercase"),
        pytest.param(False, False, id="no-config-lowercase"),
        pytest.param(True, False, id="no-config-uppercase"),
    ],
)
def test_live_handler_accepts_drupal_suffix(
    tmp_path: Path, suffix: str, uppercase: bool, configured: bool
) -> None:
    config = Config(target_dir=tmp_path) if configured else None
    handler = SimpleEventHandler(None, config=config, root_path=tmp_path)
    path = tmp_path / f"demo.{suffix.upper() if uppercase else suffix}"
    path.write_text("<?php\nfunction demo() {}\n", encoding="utf-8")

    assert handler._should_index(path)
