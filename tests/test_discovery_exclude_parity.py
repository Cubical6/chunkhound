"""Exercise the same exclude rules through serial, parallel, and live discovery."""

import ntpath
import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.types.common import Language
from chunkhound.parsers.parser_factory import create_parser_for_language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from chunkhound.services.realtime_path_filter import RealtimePathFilter
from tests.ignore._git_isolation import git_config_home

PYTHON_INCLUDES = ["**/*.py"]
ALWAYS_KEPT = ("Build/t.py", "src/main.py")
VENDOR_FILES = ("vendor/keep.py", "vendor/x.py", "vendor/sub/y.py", "a/vendor/n.py")


@pytest.fixture
def project_root(tmp_path: Path) -> Iterator[Path]:
    """Provide a project unaffected by the developer's global ignore rules."""
    root = tmp_path.resolve() / "project"
    root.mkdir()
    with git_config_home(tmp_path / "git-home"):
        yield root


def _config(root: Path, excludes: list[str] | None = None) -> Config:
    """Configure traversal for small, isolated project trees."""
    indexing: dict[str, object] = {
        "discovery_backend": "python",
        "min_dirs_for_parallel": 1,
        "max_discovery_workers": 2,
    }
    if excludes is not None:
        indexing["exclude"] = excludes
    return Config(
        target_dir=root,
        indexing=indexing,
        skip_layers={"env", "global", "local_config", "config_file"},
    )


@contextmanager
def _coordinator(
    root: Path, config: Config, db_path: Path | str = ":memory:"
) -> Iterator[IndexingCoordinator]:
    """Provide a coordinator backed by a database that is closed after discovery."""
    db = DuckDBProvider(db_path, base_directory=root)
    db.connect()
    try:
        parser = create_parser_for_language(Language.PYTHON)
        yield IndexingCoordinator(
            db, root, language_parsers={Language.PYTHON: parser}, config=config
        )
    finally:
        db.disconnect()


def _write_files(root: Path, paths: Iterable[str]) -> None:
    """Populate the project with source files for discovery."""
    for relative in paths:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 1\n", encoding="utf-8")


async def _assert_batch_files(
    root: Path, config: Config, caller: list[str], expected: list[str]
) -> None:
    """Check both batch modes without letting the parallel check fall back."""
    with _coordinator(root, config) as coordinator:
        serial = await coordinator._discover_files(
            root, PYTHON_INCLUDES, caller, parallel_discovery=False
        )
        assert sorted(path.relative_to(root).as_posix() for path in serial) == expected

        parallel = await coordinator._discover_files_parallel(
            root, PYTHON_INCLUDES, caller
        )
        assert parallel is not None
        assert sorted(
            path.relative_to(root).as_posix() for path in parallel
        ) == expected


def _assert_live_files(root: Path, config: Config, expected: list[str]) -> None:
    """Check the live verdict for every source file in the project."""
    path_filter = RealtimePathFilter(config=config, root_path=root)
    assert sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if path_filter.should_index(path)
    ) == expected


@pytest.mark.parametrize(
    ("excludes", "files"),
    [
        pytest.param(["Widget"], ["widget/x.py"], id="literal-case"),
        pytest.param(None, ["Build/x.py", "Out/x.py"], id="default-directory-case"),
    ],
)
async def test_excludes_keep_case_under_windows_normcase(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    excludes: list[str] | None,
    files: list[str],
) -> None:
    _write_files(project_root, files)
    config = _config(project_root, excludes)
    monkeypatch.setattr(os.path, "normcase", ntpath.normcase)
    await _assert_batch_files(project_root, config, [], sorted(files))
    _assert_live_files(project_root, config, sorted(files))
