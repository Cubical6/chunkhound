"""Exercise the same exclude rules through serial, parallel, and live discovery."""

import asyncio
import ntpath
import os
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.types.common import Language
from chunkhound.parsers.parser_factory import create_parser_for_language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import (
    DiscoveryResult,
    IndexingCoordinator,
)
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


NESTED_VENDOR_FILES = ("a/vendor/n.py", "a/vendor/keep.py")
GIT_VENDOR_FILES = (*VENDOR_FILES[:3], *NESTED_VENDOR_FILES)
GIT_INCLUDES = ["**/*.py", "**/*.js"]


@dataclass(frozen=True)
class _GitExcludeCase:
    """Describe a real repository scan and its expected non-control paths."""

    excludes: tuple[str, ...]
    kept: tuple[str, ...] = ()
    files: tuple[str, ...] = GIT_VENDOR_FILES
    compare_live: bool = True
    backend: str = "python"
    nested: str = ""
    gitignore: str = ""
    global_ignore: str = ""
    caller: tuple[str, ...] = ()
    database: str = ""


def _git(root: Path, *args: str) -> None:
    """Set up repository boundaries with the real Git CLI."""
    subprocess.run(["git", *args], cwd=root, check=True, timeout=15)


def _git_config(root: Path, excludes: Iterable[str], backend: str = "python") -> Config:
    """Use Git-backed discovery when the workspace contains repositories."""
    config = _config(root, list(excludes))
    config.indexing.discovery_backend = "auto"
    config.indexing.gitignore_backend = backend
    config.indexing.min_dirs_for_parallel = 4
    return config


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**"),
                (*NESTED_VENDOR_FILES, "vendor/sub/y.py"),
            ),
            id="reported-reinclude",
        ),
        pytest.param(
            _GitExcludeCase(("!vendor/sub/**", "vendor/**"), NESTED_VENDOR_FILES),
            id="reversed",
        ),
        pytest.param(
            _GitExcludeCase(("**/vendor/**", "!vendor/keep.py"), ("vendor/keep.py",)),
            id="anchored-reinclude",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/*.py"),
                (*NESTED_VENDOR_FILES, "vendor/keep.py", "vendor/x.py"),
            ),
            id="star-does-not-cross-slash",
        ),
        pytest.param(
            _GitExcludeCase(("**/vendor/**", "!**/vendor/**"), GIT_VENDOR_FILES),
            id="recursive-reinclude",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/*", "!vendor/keep.py"),
                (*NESTED_VENDOR_FILES, "vendor/keep.py"),
            ),
            id="reinclude-one-file",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**", "vendor/sub/y.py"),
                NESTED_VENDOR_FILES,
            ),
            id="excluded-again",
        ),
        pytest.param(
            _GitExcludeCase(("vendor/",), GIT_VENDOR_FILES, compare_live=False),
            id="keep-legacy-directory-verdict",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/", "!vendor/keep.py"), GIT_VENDOR_FILES, compare_live=False
            ),
            id="negation-keeps-legacy-directory-verdict",
        ),
        pytest.param(
            _GitExcludeCase(
                ("!**/*.min.js",), ("vendor/sub/a.min.js",), ("vendor/sub/a.min.js",)
            ),
            id="lift-default-file-exclude",
        ),
        pytest.param(
            _GitExcludeCase(("!dist/keep.py",), files=("dist/keep.py",)),
            id="keep-heavy-directory-pruned",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**"),
                (*NESTED_VENDOR_FILES, "vendor/sub/y.py"),
                nested="vendor/sub",
            ),
            id="reinclude-nested-repo-python",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**"),
                (*NESTED_VENDOR_FILES, "vendor/sub/y.py"),
                backend="libgit2",
                nested="vendor/sub",
            ),
            id="reinclude-nested-repo-libgit2",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**"),
                ("vendor/sub/vendor/inner.py",),
                files=("vendor/sub/vendor/inner.py",),
                backend="libgit2",
                nested="vendor/sub",
            ),
            id="libgit2-does-not-reapply-config-inside-nested-repo",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/**", "!vendor/sub/**"),
                NESTED_VENDOR_FILES,
                compare_live=False,
                global_ignore="y.py",
            ),
            id="global-ignore-wins",
        ),
        pytest.param(
            _GitExcludeCase(
                ("!vendor/keep.py",),
                NESTED_VENDOR_FILES,
                compare_live=False,
                caller=("vendor/**",),
            ),
            id="caller-only-exclude-wins",
        ),
        pytest.param(
            _GitExcludeCase(
                ("!**",), files=(), compare_live=False, database="index.duckdb"
            ),
            id="database-wins",
        ),
        pytest.param(
            _GitExcludeCase(
                ("!**",), files=(), compare_live=False, database="index[1].duckdb"
            ),
            id="literal-database-wins",
        ),
        pytest.param(
            _GitExcludeCase(
                (),
                ("skip/inner/a.py",),
                ("skip/inner/a.py", "skip/b.py"),
                backend="libgit2",
                nested="skip/inner",
                gitignore="skip/",
            ),
            id="gitignored-nested-repo-libgit2",
        ),
        pytest.param(
            _GitExcludeCase(
                (),
                files=("skip/inner/a.py", "skip/b.py"),
                nested="skip/inner",
                gitignore="skip/",
            ),
            id="gitignored-nested-repo-python",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/*.py", "!vendor/keep.py"),
                (*NESTED_VENDOR_FILES, "vendor/keep.py"),
                compare_live=False,
            ),
            id="native-admission-alone-is-not-a-reinclude",
        ),
        pytest.param(
            _GitExcludeCase(
                ("vendor/", "!vendor/sub/y.py"),
                ("vendor/sub/y.py",),
                files=("vendor/sub/y.py", "vendor/sub/other.py"),
                nested="vendor/sub",
            ),
            id="config-reopened-repo-does-not-admit-unrelated-files",
        ),
    ],
)
async def test_git_backed_discovery_exclude_parity(
    project_root: Path, case: _GitExcludeCase
) -> None:
    control = "src/m.py"
    _write_files(project_root, (*case.files, control))
    _git(project_root, "init", "-q")
    if case.nested:
        _git(project_root / case.nested, "init", "-q")
    if case.gitignore:
        (project_root / ".gitignore").write_text(
            f"{case.gitignore}\n", encoding="utf-8"
        )
    if case.global_ignore:
        (Path.home() / ".gitignore_global").write_text(
            f"{case.global_ignore}\n", encoding="utf-8"
        )

    config = _git_config(project_root, case.excludes, case.backend)
    config.indexing.include = GIT_INCLUDES
    caller = [*config.indexing.exclude, *case.caller]
    db_path = project_root / case.database if case.database else ":memory:"
    includes = [*GIT_INCLUDES, "**/*.duckdb"] if case.database else GIT_INCLUDES
    with _coordinator(project_root, config, db_path) as coordinator:
        if case.database:
            assert (project_root / case.database).is_file()
        found = await coordinator._discover_files(
            project_root, includes, caller, parallel_discovery=False
        )
        assert not found.incomplete

    expected = sorted((control, *case.kept))
    assert sorted(p.relative_to(project_root).as_posix() for p in found) == expected
    if case.compare_live:
        path_filter = RealtimePathFilter(config=config, root_path=project_root)
        assert sorted(
            p
            for p in (*case.files, control)
            if path_filter.should_index(project_root / p)
        ) == expected


def _add_linked_worktree(project_root: Path, relative: str) -> None:
    """Create a real worktree with its own tracked file."""
    source = project_root.parent / "worktree-source"
    _write_files(source, ["a.py"])
    _git(source, "init", "-q")
    _git(source, "add", "a.py")
    _git(
        source,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "Initial commit",
    )
    worktree = project_root / relative
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(source, "worktree", "add", "-q", "--detach", str(worktree))
    assert (worktree / ".git").is_file()


@dataclass(frozen=True)
class _IgnoredRepoCase:
    """Describe ignored repository boundaries and their admitted source files."""

    repos: tuple[str, ...]
    kept_libgit2: tuple[str, ...] = ()
    kept_python: tuple[str, ...] = ()
    gitignore: str = "skip/"
    linked: bool = False
    nested: bool = False


@pytest.mark.parametrize("backend", ["python", "libgit2", "rust-libgit2"])
@pytest.mark.parametrize(
    "case",
    [
        pytest.param(_IgnoredRepoCase(("skip/one",), ("skip/one/a.py",)), id="nested"),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/one", "skip/two"), ("skip/one/a.py", "skip/two/a.py")
            ),
            id="siblings",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/one/two/three/four/repo",),
                ("skip/one/two/three/four/repo/a.py",),
            ),
            id="deep",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/deep/worktree",), ("skip/deep/worktree/a.py",), linked=True
            ),
            id="linked-worktree",
        ),
        pytest.param(
            _IgnoredRepoCase(("skip/inner",), ("skip/inner/a.py",), linked=True),
            id="worktree-below-ignored-parent",
        ),
        pytest.param(
            _IgnoredRepoCase(("direct",), gitignore="direct/", linked=True),
            id="direct-ignored-worktree",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("direct",),
                ("direct/nested/n.py",),
                gitignore="direct/",
                linked=True,
                nested=True,
            ),
            id="direct-ignored-worktree-with-nested-repo",
        ),
        pytest.param(
            _IgnoredRepoCase(("skip/inner",), gitignore="inner/", linked=True),
            id="worktree-ignored-by-name",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/inner",),
                ("skip/inner/nested/n.py",),
                gitignore="inner/",
                linked=True,
                nested=True,
            ),
            id="worktree-ignored-by-name-with-nested-repo",
        ),
        pytest.param(
            _IgnoredRepoCase(("skip/inner",), gitignore="skip/*", linked=True),
            id="worktree-ignored-by-glob",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/inner",),
                ("skip/inner/nested/n.py",),
                gitignore="skip/*",
                linked=True,
                nested=True,
            ),
            id="worktree-ignored-by-glob-with-nested-repo",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("direct",), ("direct/a.py",), ("direct/a.py",), gitignore="direct/"
            ),
            id="direct-full-repo",
        ),
        pytest.param(
            _IgnoredRepoCase(
                ("skip/inner",),
                ("skip/inner/a.py",),
                ("skip/inner/a.py",),
                gitignore="inner/",
            ),
            id="full-repo-ignored-by-name",
        ),
    ],
)
async def test_git_backed_scan_finds_only_libgit2_repos_below_gitignored_paths(
    project_root: Path, backend: str, case: _IgnoredRepoCase
) -> None:
    _write_files(project_root, ["src/m.py"])
    if case.gitignore == "skip/":
        _write_files(project_root, ["skip/b.py"])
    _git(project_root, "init", "-q")
    (project_root / ".gitignore").write_text(
        f"{case.gitignore}\n", encoding="utf-8"
    )
    if case.linked:
        _add_linked_worktree(project_root, case.repos[0])
    else:
        _write_files(project_root, [f"{repo}/a.py" for repo in case.repos])
        for repo in case.repos:
            _git(project_root / repo, "init", "-q")
    if case.nested:
        nested_repo = f"{case.repos[0]}/nested"
        _write_files(project_root, [f"{nested_repo}/n.py"])
        _git(project_root / nested_repo, "init", "-q")

    config = _git_config(project_root, (), backend)
    kept = case.kept_python if backend == "python" else case.kept_libgit2
    expected = sorted(["src/m.py", *kept])
    with _coordinator(project_root, config) as coordinator:
        found = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert not found.incomplete
    assert sorted(p.relative_to(project_root).as_posix() for p in found) == expected
    _assert_live_files(project_root, config, expected)


async def test_git_backed_scan_checks_tracked_ignored_files_only_in_new_roots(
    project_root: Path,
) -> None:
    nested = project_root / "skip/inner"
    _write_files(
        project_root,
        ["tracked.py", "src/m.py", "skip/inner/tracked.py", "skip/inner/a.py"],
    )
    _git(project_root, "init", "-q")
    _git(nested, "init", "-q")
    (project_root / ".gitignore").write_text("skip/\ntracked.py\n", encoding="utf-8")
    (nested / ".gitignore").write_text("tracked.py\n", encoding="utf-8")
    for repo in (project_root, nested):
        _git(repo, "add", "-f", "tracked.py")

    config = _git_config(project_root, (), "libgit2")
    with _coordinator(project_root, config) as coordinator:
        found = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert not found.incomplete
    assert sorted(p.relative_to(project_root).as_posix() for p in found) == [
        "skip/inner/a.py",
        "src/m.py",
        "tracked.py",
    ]
    _assert_live_files(project_root, config, ["skip/inner/a.py", "src/m.py"])


@pytest.mark.parametrize("failure", ["build", "check"])
async def test_git_backed_extra_repo_matcher_failure_marks_discovery_incomplete(
    project_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from chunkhound.utils import ignore_engine, rust_ignore_matcher

    def fail_matcher(*args: object, **kwargs: object) -> None:
        """Simulate a failure at the native ignore boundary."""
        raise RuntimeError("Native matcher unavailable")

    _write_files(project_root, ["skip/inner/a.py", "src/m.py"])
    _git(project_root, "init", "-q")
    _git(project_root / "skip/inner", "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    if failure == "build":
        monkeypatch.setattr(
            ignore_engine, "build_repo_aware_ignore_engine", fail_matcher
        )
    else:
        monkeypatch.setattr(
            rust_ignore_matcher.RustIgnoreMatcher, "matches", fail_matcher
        )

    config = _git_config(project_root, (), "libgit2")
    with _coordinator(project_root, config) as coordinator:
        found = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert found.incomplete
    assert found == [project_root / "src/m.py"]


async def test_git_backed_scan_keeps_native_walk_files_when_it_finds_more_roots(
    project_root: Path,
) -> None:
    expected = ["existing/m.py", "vendor/sub/y.py"]
    _write_files(project_root, expected)
    _git(project_root / "existing", "init", "-q")
    _git(project_root / "vendor/sub", "init", "-q")
    (project_root / ".gitignore").write_text("vendor/\n", encoding="utf-8")
    config = _git_config(project_root, ["vendor/*.py"], "libgit2")
    config.indexing.workspace_gitignore_nonrepo = True
    with _coordinator(project_root, config) as coordinator:
        found = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert not found.incomplete
    assert sorted(p.relative_to(project_root).as_posix() for p in found) == expected


async def test_git_backed_rescan_rechecks_roots_when_excludes_are_reordered(
    project_root: Path,
) -> None:
    keep = "src/m.py"
    nested = "vendor/sub/y.py"
    _write_files(project_root, [keep, nested])
    _git(project_root, "init", "-q")
    _git(project_root / "vendor/sub", "init", "-q")
    config = _git_config(project_root, ["vendor/sub/", "!vendor/sub/"])
    with _coordinator(project_root, config) as coordinator:
        before = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
        config.indexing.exclude = ["!vendor/sub/", "vendor/sub/"]
        after = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert not before.incomplete and not after.incomplete
    assert before == [project_root / keep, project_root / nested]
    assert after == [project_root / keep]


@pytest.mark.parametrize(
    ("excludes", "kept"),
    [
        pytest.param(
            ["vendor/*.py", "!vendor/keep.py"],
            ["vendor/keep.py", "vendor/sub/y.py"],
            id="preserve-empty-git-listing-fallback",
        ),
        pytest.param(
            ["vendor/**", "!vendor/sub/**"],
            ["src/m.py", "vendor/sub/y.py"],
            id="preserve-reincluded-row",
        ),
    ],
)
async def test_git_backed_rescan_preserves_indexed_rows(
    project_root: Path, excludes: list[str], kept: list[str]
) -> None:
    deleted = "obsolete.py"
    _write_files(project_root, [*kept, deleted])
    _git(project_root, "init", "-q")
    config = _git_config(project_root, ())
    config.indexing.discovery_backend = "git_only"
    db_path = project_root.parent / "index.duckdb"
    with _coordinator(project_root, config, db_path) as coordinator:
        await coordinator.process_directory(
            project_root, PYTHON_INCLUDES, config.indexing.exclude
        )
        for path in (*kept, deleted):
            assert coordinator._db.get_file_by_path(path) is not None

        (project_root / deleted).unlink()
        config.indexing.exclude = excludes
        await coordinator.process_directory(
            project_root, PYTHON_INCLUDES, config.indexing.exclude
        )
        for path in kept:
            assert coordinator._db.get_file_by_path(path) is not None
        assert coordinator._db.get_file_by_path(deleted) is None


@pytest.mark.parametrize("failure", ["build", "check", "no-negation"])
async def test_git_backed_negation_matcher_failure_marks_discovery_incomplete(
    project_root: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from chunkhound.utils import rust_ignore_matcher

    native_matcher = rust_ignore_matcher._NativeIgnoreMatcher
    native_matches = rust_ignore_matcher.RustIgnoreMatcher.matches
    build_attempts = 0

    def fail_build(
        root: str,
        sources: list[str],
        excludes: list[str],
        backend: str,
        overlay: bool | None,
    ) -> rust_ignore_matcher._NativeIgnoreMatcher:
        """Simulate a failure at the native constructor boundary."""
        nonlocal build_attempts
        if sources == ["config"]:
            build_attempts += 1
            raise RuntimeError("Native matcher unavailable")
        return native_matcher(root, sources, excludes, backend, overlay)

    def fail_check(
        self: rust_ignore_matcher.RustIgnoreMatcher, path: Path, is_dir: bool = False
    ) -> rust_ignore_matcher.MatchInfo | None:
        """Simulate a failure after successful matcher construction."""
        if self.sources == ("config",):
            raise RuntimeError("Native matcher check failed")
        return native_matches(self, path, is_dir)

    excludes = ["vendor/**"]
    if failure != "no-negation":
        excludes.append("!vendor/sub/**")
    if failure == "check":
        monkeypatch.setattr(
            rust_ignore_matcher.RustIgnoreMatcher, "matches", fail_check
        )
    else:
        monkeypatch.setattr(rust_ignore_matcher, "_NativeIgnoreMatcher", fail_build)

    _git(project_root, "init", "-q")
    _write_files(project_root, ["src/m.py", "vendor/sub/y.py"])
    config = _git_config(project_root, excludes)
    with _coordinator(project_root, config) as coordinator:
        found = await coordinator._discover_files(
            project_root,
            PYTHON_INCLUDES,
            config.indexing.exclude,
            parallel_discovery=False,
        )
    assert found == [project_root / "src/m.py"]
    assert found.incomplete == (failure != "no-negation")
    if failure == "no-negation":
        assert build_attempts == 0


async def _scan_git_files(
    coordinator: IndexingCoordinator, root: Path, config: Config
) -> DiscoveryResult:
    """List Python sources using the same coordinator for each scan."""
    return await coordinator._discover_files(
        root, PYTHON_INCLUDES, config.indexing.exclude, parallel_discovery=False
    )


@pytest.mark.parametrize(
    ("backend", "exclude_mode", "gitignored", "kept"),
    [
        pytest.param("python", "combined", True, False, id="python-tracked-ignored"),
        pytest.param("python", "config_only", True, True, id="config-only"),
        pytest.param("libgit2", "combined", True, False, id="libgit2-tracked-ignored"),
        pytest.param("python", "combined", False, True, id="not-gitignored"),
    ],
)
async def test_git_backed_reincluded_tracked_file_must_pass_live_filter(
    project_root: Path, backend: str, exclude_mode: str, gitignored: bool, kept: bool
) -> None:
    target = "vendor/keep.py"
    _write_files(project_root, ["src/m.py", target])
    _git(project_root, "init", "-q")
    if gitignored:
        (project_root / ".gitignore").write_text(f"{target}\n", encoding="utf-8")
    _git(project_root, "add", "-f", target)
    config = _git_config(project_root, ["vendor/**", f"!{target}"], backend)
    config.indexing.exclude_mode = exclude_mode

    with _coordinator(project_root, config) as coordinator:
        found = await _scan_git_files(coordinator, project_root, config)
    path_filter = RealtimePathFilter(config=config, root_path=project_root)
    assert path_filter.should_index(project_root / target) == kept
    assert not found.incomplete
    expected = [project_root / "src/m.py"]
    if kept:
        expected.append(project_root / target)
    assert found == expected


async def test_git_backed_reinclude_marks_scan_partial_when_live_filter_fails(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chunkhound.utils import ignore_engine

    _write_files(project_root, ["src/m.py", "vendor/keep.py"])
    _git(project_root, "init", "-q")
    config = _git_config(project_root, ["vendor/**", "!vendor/keep.py"])
    config.indexing.discovery_backend = "git_only"
    sources = config.indexing.resolve_ignore_sources()
    build = ignore_engine.build_repo_aware_ignore_engine

    def fail_live_matcher(
        root: Path, matcher_sources: list[str], *args: Any, **kwargs: Any
    ) -> Any:
        """Leave the config-only matcher working but fail live's combined matcher."""
        if matcher_sources == sources:
            raise RuntimeError("Live ignore sources unavailable")
        return build(root, matcher_sources, *args, **kwargs)

    monkeypatch.setattr(
        ignore_engine, "build_repo_aware_ignore_engine", fail_live_matcher
    )
    with _coordinator(project_root, config) as coordinator:
        found = await _scan_git_files(coordinator, project_root, config)
    assert found.incomplete
    assert found == [project_root / "src/m.py"]


@pytest.mark.parametrize(
    ("location", "target", "live_keeps"),
    [
        pytest.param("skip/inner", "../b.py", False, id="ignored-target"),
        pytest.param("skip/inner", "a.py", None, id="same-repository-target"),
        pytest.param("skip/inner", "a.txt", False, id="target-not-included"),
        pytest.param("src", "../skip/b.py", False, id="legacy-link-stays"),
    ],
)
async def test_git_backed_scan_checks_link_targets_only_for_additions(
    project_root: Path, location: str, target: str, live_keeps: bool | None
) -> None:
    nested = "skip/inner/a.py"
    _write_files(project_root, ["src/m.py", nested, "skip/inner/a.txt", "skip/b.py"])
    _git(project_root, "init", "-q")
    _git(project_root / "skip/inner", "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    link = project_root / location / "link.py"
    # Windows does not follow link targets with forward slashes.
    link.symlink_to(Path(target))
    assert link.is_file()

    config = _git_config(project_root, (), "libgit2")
    config.indexing.include = PYTHON_INCLUDES
    with _coordinator(project_root, config) as coordinator:
        found = await _scan_git_files(coordinator, project_root, config)
    path_filter = RealtimePathFilter(config=config, root_path=project_root)
    admitted = path_filter.should_index(link)
    assert not path_filter.is_degraded
    if live_keeps is not None:
        assert admitted == live_keeps
    expected = {project_root / "src/m.py", project_root / nested}
    if location == "src" or admitted:
        expected.add(link)
    assert not found.incomplete
    assert set(found) == expected


@pytest.mark.parametrize(
    ("backend", "worktree"),
    [
        pytest.param("libgit2", "skip/wt", id="libgit2-ignored"),
        pytest.param("libgit2", "wt", id="libgit2-not-ignored"),
        pytest.param("python", "wt", id="python-not-ignored"),
    ],
)
async def test_git_backed_rescan_cleans_up_removed_worktree_and_deleted_files(
    project_root: Path, backend: str, worktree: str
) -> None:
    kept, obsolete, linked = "src/m.py", "src/obsolete.py", f"{worktree}/a.py"
    _write_files(project_root, [kept, obsolete])
    _git(project_root, "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    _add_linked_worktree(project_root, worktree)
    config = _git_config(project_root, (), backend)
    db_path = project_root.parent / "index.duckdb"
    with _coordinator(project_root, config, db_path) as coordinator:
        await coordinator.process_directory(
            project_root, PYTHON_INCLUDES, config.indexing.exclude
        )
        for path in (kept, obsolete, linked):
            assert coordinator._db.get_file_by_path(path) is not None

        _git(
            project_root.parent / "worktree-source",
            "worktree",
            "remove",
            str(project_root / worktree),
        )
        (project_root / obsolete).unlink()
        await coordinator.process_directory(
            project_root, PYTHON_INCLUDES, config.indexing.exclude
        )
        assert coordinator._db.get_file_by_path(kept) is not None
        assert coordinator._db.get_file_by_path(linked) is None
        assert coordinator._db.get_file_by_path(obsolete) is None


async def test_git_backed_rescan_finds_a_new_repo_below_an_ignored_directory(
    project_root: Path,
) -> None:
    kept = project_root / "src/m.py"
    nested = project_root / "skip/inner/a.py"
    _write_files(project_root, ["src/m.py", "skip/inner/a.py"])
    _git(project_root, "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    config = _git_config(project_root, (), "libgit2")
    with _coordinator(project_root, config) as coordinator:
        before = await _scan_git_files(coordinator, project_root, config)
        _git(nested.parent, "init", "-q")
        after = await _scan_git_files(coordinator, project_root, config)

    assert not before.incomplete and not after.incomplete
    assert before == [kept]
    assert after == [nested, kept]
    path_filter = RealtimePathFilter(config=config, root_path=project_root)
    assert path_filter.should_index(nested)


@pytest.mark.parametrize(
    ("blocked_relative", "once"),
    [
        pytest.param("skip", False, id="unreadable-parent-repeated"),
        pytest.param("skip/inner", False, id="unreadable-repo-with-stat-able-git"),
        pytest.param("skip", True, id="one-probe-misses-root-that-others-find"),
    ],
)
async def test_git_backed_rescan_keeps_rows_after_a_repo_probe_cannot_list(
    project_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocked_relative: str,
    once: bool,
) -> None:
    kept, nested, obsolete = "src/m.py", "skip/inner/a.py", "src/obsolete.py"
    _write_files(project_root, [kept, nested, obsolete])
    _git(project_root, "init", "-q")
    _git(project_root / "skip/inner", "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    config = _git_config(project_root, (), "libgit2")
    db_path = project_root.parent / "index.duckdb"
    blocked = project_root / blocked_relative
    scandir = os.scandir
    failures = 0

    def fail_listing(path: str | Path = ".") -> Any:
        """Fail a real directory listing without depending on user permissions."""
        nonlocal failures
        if path in (blocked, str(blocked)) and (not once or not failures):
            failures += 1
            raise PermissionError("Cannot list the repository path")
        return scandir(path)

    with _coordinator(project_root, config, db_path) as coordinator:
        await coordinator.process_directory(
            project_root, PYTHON_INCLUDES, config.indexing.exclude
        )
        for path in (kept, nested, obsolete):
            assert coordinator._db.get_file_by_path(path) is not None

        (project_root / obsolete).unlink()
        assert (project_root / "skip/inner/.git").stat()
        monkeypatch.setattr(os, "scandir", fail_listing)
        for _ in range(2 if blocked_relative == "skip" and not once else 1):
            await coordinator.process_directory(
                project_root, PYTHON_INCLUDES, config.indexing.exclude
            )
            # Deleting the unrelated obsolete row would prove cleanup was enabled.
            for path in (kept, nested, obsolete):
                assert coordinator._db.get_file_by_path(path) is not None
        assert failures > 0
        if once:
            await coordinator.process_directory(
                project_root, PYTHON_INCLUDES, config.indexing.exclude
            )
            assert coordinator._db.get_file_by_path(obsolete) is None


async def test_git_backed_rescan_forgets_a_readable_worktree_now_ignored(
    project_root: Path,
) -> None:
    kept, linked = project_root / "src/m.py", project_root / "wt/a.py"
    _write_files(project_root, ["src/m.py"])
    _git(project_root, "init", "-q")
    _add_linked_worktree(project_root, "wt")
    config = _git_config(project_root, (), "libgit2")
    with _coordinator(project_root, config) as coordinator:
        before = await _scan_git_files(coordinator, project_root, config)
        (project_root / ".gitignore").write_text("wt/\n", encoding="utf-8")
        first = await _scan_git_files(coordinator, project_root, config)
        second = await _scan_git_files(coordinator, project_root, config)

    assert not before.incomplete
    assert before == [kept, linked]
    assert first.incomplete and first == [kept]
    assert not second.incomplete and second == [kept]


async def test_overlapping_git_discovery_does_not_reuse_an_older_scan_probe(
    project_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chunkhound.utils import ignore_engine

    kept, nested = project_root / "src/m.py", project_root / "skip/inner/a.py"
    _write_files(project_root, ["src/m.py", "skip/inner/a.py"])
    _git(project_root, "init", "-q")
    (project_root / ".gitignore").write_text("skip/\n", encoding="utf-8")
    config = _git_config(project_root, (), "libgit2")
    config.indexing.discovery_backend = "git_only"
    detect = ignore_engine.detect_repo_roots
    older_detected, release_older = Event(), Event()
    newer_preparing, release_newer = Event(), Event()

    def pause_older_probe(*args: Any, **kwargs: Any) -> list[Path]:
        """Hold the old widened probe after it reads the tree."""
        roots = detect(*args, **kwargs)
        if not kwargs["prune_ignored_gitfile_roots"] and not older_detected.is_set():
            older_detected.set()
            if not release_older.wait(15):
                raise TimeoutError("Old root probe was not released")
        return roots

    monkeypatch.setattr(ignore_engine, "detect_repo_roots", pause_older_probe)
    with _coordinator(project_root, config) as coordinator:
        prepare = coordinator._prepare_discovery

        def pause_newer_preparation(*args: Any) -> Any:
            """Hold the new scan before it can look up roots."""
            if older_detected.is_set():
                newer_preparing.set()
                if not release_newer.wait(15):
                    raise TimeoutError("New scan was not released")
            return prepare(*args)

        monkeypatch.setattr(coordinator, "_prepare_discovery", pause_newer_preparation)
        older = asyncio.create_task(_scan_git_files(coordinator, project_root, config))
        tasks = [older]
        try:
            assert await asyncio.to_thread(older_detected.wait, 15)
            _git(nested.parent, "init", "-q")
            newer = asyncio.create_task(
                _scan_git_files(coordinator, project_root, config)
            )
            tasks.append(newer)
            assert await asyncio.to_thread(newer_preparing.wait, 15)
            release_older.set()
            before = await older
            release_newer.set()
            after = await newer
        finally:
            release_older.set()
            release_newer.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    assert not before.incomplete and before == [kept]
    assert not after.incomplete and after == [nested, kept]
