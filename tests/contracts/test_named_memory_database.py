from pathlib import Path

import pytest

from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.providers.database.duckdb_provider import DuckDBProvider


def memory_path(tmp_path: Path, kind: str) -> Path | str:
    """Build a unique in-memory database identifier for the selected form."""
    if kind == "plain":
        return ":memory:"
    if kind == "named":
        return f":memory:{tmp_path.name}.db"
    return Path(f":memory:{tmp_path.name}/nested.db")


@pytest.mark.parametrize("kind", ["plain", "named", "nested-path"])
def test_memory_database_ignores_read_only_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.chdir(tmp_path)
    path = memory_path(tmp_path, kind)
    provider = DuckDBProvider(
        path, base_directory=tmp_path, config=DatabaseConfig(read_only=True)
    )
    try:
        provider.connect()
        provider.execute_query(
            "INSERT INTO files (path, name) VALUES ('keep.py', 'keep')"
        )

        assert provider.execute_query("SELECT path FROM files") == [{"path": "keep.py"}]
        assert list(tmp_path.iterdir()) == []
    finally:
        provider.close()


@pytest.mark.parametrize("kind", ["plain", "named", "nested-path"])
def test_memory_database_compaction_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.chdir(tmp_path)
    path = memory_path(tmp_path, kind)
    provider = DuckDBProvider(path, base_directory=tmp_path)
    try:
        provider.connect()
        provider.execute_query(
            "INSERT INTO files (path, name) VALUES ('keep.py', 'keep')"
        )

        assert provider.compact_database() == 0
        last = provider.compaction_status()["last"]
        assert last is not None
        assert last["outcome"] == "skipped"
        assert last["reason"] == "In-memory database"
        assert provider.execute_query("SELECT path FROM files") == [{"path": "keep.py"}]
        assert list(tmp_path.iterdir()) == []
    finally:
        provider.close()
