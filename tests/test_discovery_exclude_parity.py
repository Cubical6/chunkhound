"""Exercise the same exclude rules through serial, parallel, and live discovery."""

import ntpath
import os
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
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
    ("config_excludes", "caller", "kept_vendor"),
    [
        pytest.param(
            ["vendor/", "!vendor/keep.py"],
            ["!/vendor/"],
            VENDOR_FILES[:3],
            id="caller-reopens-root-with-file-negation",
        ),
        pytest.param(
            ["vendor/"], ["!/vendor/"], VENDOR_FILES[:3], id="caller-reopens-root"
        ),
        pytest.param(["vendor/"], [], (), id="config-excludes-vendor"),
        pytest.param([], ["vendor/"], (), id="caller-excludes-vendor"),
        pytest.param(
            ["!vendor/", "vendor/"],
            ["!vendor/"],
            VENDOR_FILES,
            id="repeated-caller-negation-wins",
        ),
        pytest.param(
            ["**/vendor/**"],
            ["!**/vendor/**"],
            VENDOR_FILES,
            id="caller-reopens-contents",
        ),
        pytest.param(
            ["vendor/", "!vendor/keep.py"],
            ["vendor/", "!vendor/keep.py"],
            ("vendor/keep.py",),
            id="file-negation-reopens-parent",
        ),
        pytest.param(
            ["**/vendor/**", "!vendor/keep.py"],
            ["**/vendor/**", "!vendor/keep.py"],
            ("vendor/keep.py",),
            id="file-negation-overrides-contents-rule",
        ),
        pytest.param(
            ["vendor", "!vendor"],
            ["vendor", "!vendor"],
            VENDOR_FILES,
            id="config-reopens-vendor",
        ),
        pytest.param(
            ["vendor/", "!vendor/sub/"],
            ["vendor/", "!vendor/sub/"],
            ("vendor/sub/y.py",),
            id="directory-negation-reopens-parent",
        ),
    ],
)
async def test_vendor_exclude_parity(
    project_root: Path,
    config_excludes: list[str],
    caller: list[str],
    kept_vendor: tuple[str, ...],
) -> None:
    _write_files(project_root, (*VENDOR_FILES, *ALWAYS_KEPT))
    config = _config(project_root, config_excludes)
    expected = sorted((*ALWAYS_KEPT, *kept_vendor))

    await _assert_batch_files(project_root, config, caller, expected)
    if not caller or caller == config_excludes:
        _assert_live_files(project_root, config, expected)


async def test_caller_globs_do_not_prune_literal_bracket_directories(
    project_root: Path,
) -> None:
    kept = ["[slug]/x.py", "src/main.py", "vendor[1]/x.py"]
    _write_files(project_root, [*kept, "s/x.py", "vendor/x.py", "vendor1/x.py"])
    caller = ["**/vendor[1]/**", "**/[slug]/**", "**/vendor/**"]
    await _assert_batch_files(project_root, _config(project_root), caller, kept)


@pytest.mark.parametrize(
    "db_name", ["index.duckdb", "#index.duckdb", "index[1].duckdb", "index"]
)
async def test_caller_negation_cannot_reinclude_database(
    project_root: Path, db_name: str
) -> None:
    kept = ["src/main.py", f"src/{db_name}"]
    if db_name == "index":
        kept.append("index.ts")
    _write_files(project_root, kept)
    expected = sorted(kept)
    db_path = project_root / db_name
    includes = ["**/*"]
    caller = ["!**"]
    with (
        _coordinator(project_root, _config(project_root), db_path) as coordinator,
        ExitStack() as cleanup,
    ):
        assert db_path.is_file()
        sidecar = project_root / f"{db_name}.root.json"
        if not sidecar.exists():
            sidecar.touch()
        wal = project_root / f"{db_name}.wal"
        if not wal.exists():
            wal.touch()
            # Remove the placeholder before DuckDB checkpoints on close.
            cleanup.callback(wal.unlink, missing_ok=True)

        serial = await coordinator._discover_files(
            project_root, includes, caller, parallel_discovery=False
        )
        parallel = await coordinator._discover_files_parallel(
            project_root, includes, caller
        )
        assert parallel is not None
        for files in (serial, parallel):
            relative_paths = sorted(
                path.relative_to(project_root).as_posix() for path in files
            )
            assert relative_paths == expected


async def test_parallel_does_not_replay_config_after_global_rules(
    project_root: Path,
) -> None:
    _write_files(project_root, ["src/main.py", "vendor/x.py"])
    (Path.home() / ".gitignore_global").write_text("vendor/\n", encoding="utf-8")
    config = _config(project_root, ["!vendor/"])
    db_path = project_root / "index.duckdb"
    with _coordinator(project_root, config, db_path) as coordinator:
        files = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=True,
        )
    assert files == [project_root / "src/main.py"]
    assert config.indexing.exclude == ["!vendor/"]


@pytest.mark.parametrize(
    ("pattern", "path", "kept"),
    [
        pytest.param("!**/node_modules/**", "node_modules/p.py", False, id="heavy-dir"),
        pytest.param("#draft", "#draft/d.py", True, id="gitignore-comment"),
    ],
)
async def test_special_exclude_parity(
    project_root: Path, pattern: str, path: str, kept: bool
) -> None:
    files = ["src/main.py", path]
    _write_files(project_root, files)
    config = _config(project_root, [pattern])
    expected = sorted(files if kept else files[:1])
    await _assert_batch_files(project_root, config, [], expected)
    _assert_live_files(project_root, config, expected)


@pytest.mark.parametrize(
    ("backend", "expected"),
    [
        ("python", ["src/c.py"]),
        ("libgit2", ["skip/inner/a.py", "src/c.py"]),
        ("rust-libgit2", ["skip/inner/a.py", "src/c.py"]),
    ],
)
async def test_only_libgit2_indexes_nested_repo_below_gitignored_parent(
    project_root: Path, backend: str, expected: list[str]
) -> None:
    _write_files(project_root, ["skip/inner/a.py", "skip/b.py", "src/c.py"])
    for repo in (project_root, project_root / "skip/inner"):
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, timeout=15)
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")

    config = _config(project_root)
    config.indexing.gitignore_backend = backend
    await _assert_batch_files(project_root, config, [], expected)
    _assert_live_files(project_root, config, expected)


@pytest.mark.parametrize("nested_repo", [False, True], ids=["workspace", "nested-repo"])
def test_live_rechecks_parent_after_gitignore_edit(
    project_root: Path, nested_repo: bool
) -> None:
    relative = "vendor/nested/x.py" if nested_repo else "vendor/x.py"
    _write_files(project_root, [relative])
    config = _config(project_root, ["!nothing/"])
    if nested_repo:
        # The default backend hides the nested repo under the ignored parent.
        for repo in (project_root, project_root / "vendor/nested"):
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True, timeout=15)

    gitignore = project_root / ".gitignore"
    gitignore.write_text("vendor/\n", encoding="utf-8")
    path_filter = RealtimePathFilter(config=config, root_path=project_root)
    path = project_root / relative
    assert not path_filter.should_index(path)
    gitignore.write_text("", encoding="utf-8")
    assert path_filter.should_index(path)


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
