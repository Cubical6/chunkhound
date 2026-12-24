"""Extreme file dates must not poison incremental mtime refreshes."""

import os
from pathlib import Path

import pytest

from chunkhound.core.models import File
from chunkhound.core.types.common import Language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.rust_incremental_precheck import find_rust_incremental_work
from chunkhound.utils.hashing import compute_file_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("mtime", [-1e13, 1e13])
async def test_extreme_mtime_does_not_poison_unchanged_file_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mtime: float
) -> None:
    extreme = tmp_path / "extreme.py"
    normal = tmp_path / "normal.py"
    files = [extreme, normal]
    for path in files:
        path.write_text("value = 1\n")
    # Filesystems need not support these dates. Inject the extreme timestamp
    # at the stat boundary while keeping real file contents and DB writes.
    original_stat = Path.stat

    def stat_with_extreme_mtime(
        path: Path, *, follow_symlinks: bool = True
    ) -> os.stat_result:
        result = original_stat(path, follow_symlinks=follow_symlinks)
        if path == extreme:
            return os.stat_result((*result[:8], mtime, result[9]))
        return result

    monkeypatch.setattr(Path, "stat", stat_with_extreme_mtime)

    db = DuckDBProvider(tmp_path / "index.duckdb", base_directory=tmp_path)
    db.connect()
    try:
        # Seed ordinary dates, then refresh both files together after their
        # dates change without any content change (as in a fresh checkout).
        def original_file(path: Path) -> File:
            return File(
                path=path.name,
                mtime=1000.0,
                size_bytes=path.stat().st_size,
                language=Language.PYTHON,
                content_hash=compute_file_hash(path),
            )

        db.insert_file(original_file(extreme))
        db.insert_file(original_file(normal))
        os.utime(normal, ns=(2_000_000_000_000, 2_000_000_000_000))

        first = await find_rust_incremental_work(
            db, files, tmp_path, 0.01, cleanup_scope=None
        )
        assert not first.changed
        assert first.skipped_by_hash == 2
        assert first.mtimes_refreshed == 2
        rows = db.execute_query(
            "SELECT path, EXTRACT(EPOCH FROM modified_time::TIMESTAMPTZ) "
            "AS mtime FROM files",
            [],
        )
        stored = {row["path"]: row["mtime"] for row in rows}
        assert stored[normal.name] == normal.stat().st_mtime
        assert stored[extreme.name] == (9e12 if mtime > 0 else -9e12)

        second = await find_rust_incremental_work(
            db, files, tmp_path, 0.01, cleanup_scope=None
        )
        assert not second.changed
        assert second.skipped_by_hash == 0
        assert second.mtimes_refreshed == 0
    finally:
        db.disconnect()
