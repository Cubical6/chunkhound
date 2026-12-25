"""Exercise empty discovery against the persistent Rust bulk index."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.registry import configure_registry, create_indexing_coordinator
from chunkhound.services import empty_discovery
from chunkhound.services.indexing_coordinator import IndexingCoordinator


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Create the source tree separately from the index database."""
    directory = tmp_path.resolve() / "repo"
    directory.mkdir()
    return directory


@pytest.fixture
def config(root: Path, tmp_path: Path) -> Config:
    """Use a persistent index without requiring an embedding provider."""
    return Config(
        target_dir=root,
        database={"provider": "duckdb", "path": tmp_path / "index.duckdb"},
        indexing={"include": ["**/*"], "exclude": []},
        embeddings_disabled=True,
    )


@pytest.fixture
def coordinator(config: Config) -> Iterator[IndexingCoordinator]:
    """Provide a real bulk indexer and close its database after each test."""
    configure_registry(config)
    indexer = create_indexing_coordinator()
    try:
        yield indexer
    finally:
        indexer._db.disconnect()


def _write_python(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"def {path.stem}():\n    return 1\n", encoding="utf-8")


def _index(
    coordinator: IndexingCoordinator,
    directory: Path,
    *,
    exclude: list[str] | None = None,
) -> list[str]:
    """Run bulk indexing successfully and capture empty discovery warnings."""
    warnings: list[str] = []
    sink = logger.add(
        warnings.append,
        level="WARNING",
        format="{message}",
        filter=lambda record: record["name"] == empty_discovery.__name__,
    )
    try:
        result = asyncio.run(
            coordinator.process_directory(
                directory, patterns=["**/*"], exclude_patterns=exclude or []
            )
        )
    finally:
        logger.remove(sink)
    assert result["status"] == "success", result
    assert result["pipeline"] == "rust", result
    return warnings


def _assert_indexed(coordinator: IndexingCoordinator, *paths: str) -> None:
    """Require file rows and chunks for exactly the expected paths."""
    files = coordinator._db.execute_query("SELECT path FROM files", [])
    chunks = coordinator._db.execute_query(
        "SELECT f.path FROM chunks c LEFT JOIN files f ON f.id = c.file_id", []
    )
    assert sorted(row["path"] for row in files) == sorted(paths)
    assert {row["path"] for row in chunks} == set(paths)


def _assert_empty_warning(
    warnings: list[str], directory: Path, *, kept_count: int | None = None
) -> None:
    """Require one warning and actionable guidance when cleanup is suppressed."""
    assert len(warnings) == 1, warnings
    warning = warnings[0]
    assert "no files" in warning
    assert str(directory) in warning
    if kept_count is not None:
        assert f"Indexed files kept: {kept_count}." in warning
        assert all(setting in warning for setting in ("include", "exclude", "ignore"))
        assert "delete the index database and index again" in warning


@pytest.mark.parametrize("force_reindex", [False, True], ids=["incremental", "force"])
def test_all_excluded_keeps_files_and_chunks(
    coordinator: IndexingCoordinator, config: Config, root: Path, force_reindex: bool
) -> None:
    for name in ("a.py", "b.py", "c.py"):
        _write_python(root / name)
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py", "b.py", "c.py")

    config.indexing.force_reindex = force_reindex
    warnings = _index(coordinator, root, exclude=["**/*.py"])

    _assert_empty_warning(warnings, root, kept_count=3)
    _assert_indexed(coordinator, "a.py", "b.py", "c.py")


def test_empty_discovery_stops_checking_at_the_first_existing_file(
    coordinator: IndexingCoordinator, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("a.py", "b.py", "c.py")
    indexed_paths = {root / name for name in names}
    for path in indexed_paths:
        _write_python(path)
    _index(coordinator, root)
    _assert_indexed(coordinator, *names)

    checked: list[Path] = []

    def count_stat(path: Path) -> os.stat_result:
        """Record disk checks for indexed files without changing their results."""
        if path in indexed_paths:
            checked.append(path)
        return os.stat(path)

    # Replace only the guard's reference so discovery and indexing use real stat.
    monkeypatch.setattr(empty_discovery, "os", SimpleNamespace(stat=count_stat))
    warnings = _index(coordinator, root, exclude=["**/*.py"])

    assert len(checked) == 1, checked
    _assert_empty_warning(warnings, root, kept_count=3)
    _assert_indexed(coordinator, *names)


@pytest.mark.parametrize("force_reindex", [False, True], ids=["incremental", "force"])
def test_empty_after_deletion_removes_files_and_chunks(
    coordinator: IndexingCoordinator, config: Config, root: Path, force_reindex: bool
) -> None:
    file = root / "a.py"
    _write_python(file)
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py")

    file.unlink()
    config.indexing.force_reindex = force_reindex
    warnings = _index(coordinator, root)

    _assert_empty_warning(warnings, root)
    _assert_indexed(coordinator)


def test_excluded_subdirectory_file_is_kept(
    coordinator: IndexingCoordinator, root: Path
) -> None:
    sub = root / "sub"
    _write_python(sub / "a.py")
    _write_python(root / "other" / "b.py")
    _index(coordinator, root)
    _assert_indexed(coordinator, "sub/a.py", "other/b.py")

    warnings = _index(coordinator, sub, exclude=["**/*.py"])

    _assert_empty_warning(warnings, sub, kept_count=1)
    _assert_indexed(coordinator, "sub/a.py", "other/b.py")


def test_empty_subdirectory_cleanup_ignores_existing_sibling_files(
    coordinator: IndexingCoordinator, root: Path
) -> None:
    sub = root / "sub"
    _write_python(sub / "a.py")
    _write_python(root / "other" / "b.py")
    _index(coordinator, root)
    _assert_indexed(coordinator, "sub/a.py", "other/b.py")

    (sub / "a.py").unlink()
    warnings = _index(coordinator, sub)

    _assert_empty_warning(warnings, sub)
    _assert_indexed(coordinator, "other/b.py")


def test_one_remaining_file_protects_the_whole_cleanup_scope(
    coordinator: IndexingCoordinator, root: Path
) -> None:
    _write_python(root / "a.py")
    _write_python(root / "b.py")
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py", "b.py")

    (root / "a.py").unlink()
    warnings = _index(coordinator, root, exclude=["**/*.py"])

    _assert_empty_warning(warnings, root, kept_count=2)
    _assert_indexed(coordinator, "a.py", "b.py")


def test_excluded_file_with_stat_permission_error_is_kept(
    coordinator: IndexingCoordinator, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = root / "a.py"
    _write_python(file)
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py")

    real_stat = os.stat
    real_is_file = Path.is_file

    def deny_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        """Deny metadata access only for the excluded file."""
        if not isinstance(path, int) and os.fsdecode(path) == str(file):
            raise PermissionError("stat denied")
        return real_stat(path, *args, **kwargs)

    def is_file(path: Path, *args: Any, **kwargs: Any) -> bool:
        """Apply the newer pathlib behavior to the denied path on older runtimes."""
        try:
            return real_is_file(path, *args, **kwargs)
        except PermissionError:
            if path != file:
                raise
            return False

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", deny_stat)
        patch.setattr(Path, "is_file", is_file)
        warnings = _index(coordinator, root, exclude=["**/*.py"])

    _assert_empty_warning(warnings, root, kept_count=1)
    _assert_indexed(coordinator, "a.py")


def test_first_index_of_empty_directory_warns(
    coordinator: IndexingCoordinator, root: Path
) -> None:
    warnings = _index(coordinator, root)

    _assert_empty_warning(warnings, root)
    _assert_indexed(coordinator)


def test_cleanup_disabled_keeps_deleted_files_and_chunks(
    coordinator: IndexingCoordinator, config: Config, root: Path
) -> None:
    file = root / "a.py"
    _write_python(file)
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py")

    file.unlink()
    config.indexing.cleanup = False
    warnings = _index(coordinator, root)

    _assert_empty_warning(warnings, root)
    _assert_indexed(coordinator, "a.py")


def test_nonempty_discovery_resumes_cleanup_of_excluded_files(
    coordinator: IndexingCoordinator, root: Path
) -> None:
    _write_python(root / "a.py")
    _write_python(root / "b.py")
    _index(coordinator, root)
    _assert_indexed(coordinator, "a.py", "b.py")

    warnings = _index(coordinator, root, exclude=["**/*.py"])
    _assert_empty_warning(warnings, root, kept_count=2)
    _assert_indexed(coordinator, "a.py", "b.py")

    warnings = _index(coordinator, root, exclude=["**/b.py"])

    assert not warnings
    _assert_indexed(coordinator, "a.py")
