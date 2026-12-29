from pathlib import Path

import pytest

from chunkhound.code_mapper.models import HydeConfig
from chunkhound.code_mapper.scope import collect_scope_files
from chunkhound.utils.git_safe import run_git


def test_collect_scope_files_respects_include_and_exclude(tmp_path: Path) -> None:
    project_root = tmp_path / "workspace"
    scope_path = project_root / "scope"
    src_dir = scope_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    (src_dir / "ok.py").write_text("print('ok')\n", encoding="utf-8")
    (src_dir / "secret.py").write_text("print('secret')\n", encoding="utf-8")
    (src_dir / "notes.xyz").write_text("not code\n", encoding="utf-8")

    hyde_cfg = HydeConfig(
        max_scope_files=1000,
        max_snippet_files=0,
        max_snippet_chars=0,
        max_completion_tokens=10,
        max_snippet_tokens=10,
    )

    file_paths = collect_scope_files(
        scope_path=scope_path,
        project_root=project_root,
        hyde_cfg=hyde_cfg,
        include_patterns=["**/*.py"],
        indexing_excludes=["scope/src/secret.py"],
        ignore_sources=["config"],
    )

    assert "scope/src/ok.py" in file_paths
    assert "scope/src/secret.py" not in file_paths
    assert "scope/src/notes.xyz" not in file_paths


def test_collect_scope_files_keeps_excludes_project_relative(tmp_path: Path) -> None:
    for relative in ("src/settings.py", "src/tmp/worker.py", "src/generated/drop.py"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 1\n", encoding="utf-8")

    selected = collect_scope_files(
        scope_path=tmp_path / "src",
        project_root=tmp_path,
        hyde_cfg=HydeConfig.from_env(),
        include_patterns=["**/*.py"],
        indexing_excludes=["tmp/**", "/settings.py", "src/generated/**"],
        ignore_sources=["config"],
    )

    assert set(selected) == {"src/settings.py", "src/tmp/worker.py"}


@pytest.mark.parametrize(
    ("scope", "expected"),
    [("vendor/keep", ["vendor/keep/a.py"]), ("vendor", ["vendor/keep/a.py"])],
)
def test_collect_scope_files_honors_exclude_negation_in_requested_scope(
    tmp_path: Path, scope: str, expected: list[str]
) -> None:
    keep = tmp_path / "vendor/keep"
    keep.mkdir(parents=True)
    (keep / "a.py").write_text("value = 1\n", encoding="utf-8")
    (keep.parent / "drop.py").write_text("value = 1\n", encoding="utf-8")

    assert collect_scope_files(
        scope_path=tmp_path / scope,
        project_root=tmp_path,
        hyde_cfg=HydeConfig.from_env(),
        include_patterns=["**/*.py"],
        indexing_excludes=["vendor/**", "!vendor/keep/**"],
        ignore_sources=["config"],
    ) == expected


@pytest.mark.parametrize(
    ("scope", "patterns", "max_files", "expected"),
    [
        (
            ".",
            ["**/*.py", "src/**/*.xyzunk"],
            0,
            ["other/Sibling.PY", "src/U.PY", "src/a.xyzunk", "src/d/b.xyzunk"],
        ),
        (
            "src",
            ["src/**/*.py", "src/**/*.xyzunk"],
            0,
            ["src/U.PY", "src/a.xyzunk", "src/d/b.xyzunk"],
        ),
        (".", ["src/**/*.xyzunk"], 1, ["src/a.xyzunk"]),
        (".", ["src/**/*.py", "SRC/**/*.xyzunk"], 0, ["src/U.PY"]),
        (".", ["src/**/*Dockerfile"], 0, ["src/sub/api.Dockerfile"]),
        (
            ".",
            ["a/**/b/**/*.xyzunk"],
            0,
            ["a/x/b/f.xyzunk", "a/b/g.xyzunk", "a/x/b/y/h.xyzunk"],
        ),
        (".", ["./src/**/*.xyzunk"], 0, ["src/a.xyzunk", "src/d/b.xyzunk"]),
        (".", ["/src/**/*.xyzunk"], 0, ["src/a.xyzunk", "src/d/b.xyzunk"]),
        (".", ["/src/*.xyzunk"], 0, ["src/a.xyzunk"]),
        (".", ["./src/*.xyzunk"], 0, ["src/a.xyzunk"]),
        (".", ["src/*.xyzunk"], 0, ["src/a.xyzunk"]),
        (
            ".",
            ["{project_root}/src/**/*.xyzunk"],
            0,
            ["src/a.xyzunk", "src/d/b.xyzunk"],
        ),
        (".", ["**/b/" * 40 + "*.xyzunk"], 0, []),
    ],
)
def test_collect_scope_files_applies_include_directories_before_cap(
    tmp_path: Path, scope: str, patterns: list[str], max_files: int, expected: list[str]
) -> None:
    for relative in (
        "src/a.xyzunk",
        "src/d/b.xyzunk",
        "other/c.xyzunk",
        "other/Sibling.PY",
        "src/U.PY",
        "lib/src/d/f.xyzunk",
        "src/sub/api.Dockerfile",
        "a/x/b/f.xyzunk",
        "a/b/g.xyzunk",
        "a/x/b/y/h.xyzunk",
        "a/x/c/n.xyzunk",
    ):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 1\n", encoding="utf-8")

    hyde_cfg = HydeConfig.from_env()
    hyde_cfg.max_scope_files = max_files
    selected = collect_scope_files(
        scope_path=tmp_path / scope,
        project_root=tmp_path,
        hyde_cfg=hyde_cfg,
        include_patterns=[
            pattern.replace("{project_root}", tmp_path.as_posix())
            for pattern in patterns
        ],
        indexing_excludes=[],
        ignore_sources=["config"],
    )
    assert set(selected) == set(expected)


def test_collect_scope_files_stops_at_max_scope_files(tmp_path: Path) -> None:
    project_root = tmp_path / "workspace"
    scope_path = project_root / "scope"
    src_dir = scope_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    for i in range(10):
        (src_dir / f"f{i}.py").write_text("print('x')\n", encoding="utf-8")

    hyde_cfg = HydeConfig(
        max_scope_files=3,
        max_snippet_files=0,
        max_snippet_chars=0,
        max_completion_tokens=10,
        max_snippet_tokens=10,
    )

    file_paths = collect_scope_files(
        scope_path=scope_path,
        project_root=project_root,
        hyde_cfg=hyde_cfg,
        include_patterns=["**/*.py"],
        indexing_excludes=[],
        ignore_sources=["config"],
    )

    assert len(file_paths) == 3


def _add_linked_worktree(repository: Path, worktree: Path) -> None:
    run_git(
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "seed",
        ],
        cwd=repository,
    ).check_returncode()
    run_git(
        ["worktree", "add", "-qb", "linked", str(worktree)], cwd=repository
    ).check_returncode()


def _info_exclude(repository: Path) -> Path:
    metadata = run_git(["rev-parse", "--git-path", "info/exclude"], cwd=repository)
    metadata.check_returncode()
    return repository / metadata.stdout.strip()


@pytest.mark.parametrize("repository_kind", ["ordinary", "worktree", "workspace"])
@pytest.mark.parametrize("gitignore_enabled", [True, False])
@pytest.mark.parametrize("max_scope_files", [0, 200])
def test_map_scope_honors_local_git_excludes(
    tmp_path: Path, repository_kind: str, gitignore_enabled: bool, max_scope_files: int
) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    run_git(["init", "-q"], cwd=repository).check_returncode()
    project_root = repository
    if repository_kind == "worktree":
        project_root = tmp_path / "linked"
        _add_linked_worktree(repository, project_root)
        repository = project_root
    elif repository_kind == "workspace":
        project_root = tmp_path

    _info_exclude(repository).write_text(
        "/local.py\n/restored.py\n/reopened/*\n/pruned/\n"
    )
    (repository / ".gitignore").write_text(
        "!/restored.py\n/reopened/*\n!/reopened/keep.py\n"
        "!/pruned/keep.py\n/blocked.py\n"
    )
    candidates = {
        "source.py",
        "local.py",
        "restored.py",
        "blocked.py",
        "config-only.py",
        "reopened/keep.py",
        "reopened/drop.py",
        "pruned/keep.py",
    }
    for relative in candidates:
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("value = 1\n")
    git_visible = {
        relative
        for relative in candidates
        if run_git(
            ["check-ignore", "--no-index", "-q", relative], cwd=repository
        ).returncode
        == 1
    }
    assert git_visible == {
        "source.py",
        "restored.py",
        "reopened/keep.py",
        "config-only.py",
    }
    prefix = "repository/" if repository_kind == "workspace" else ""
    hyde_cfg = HydeConfig.from_env()
    hyde_cfg.max_scope_files = max_scope_files
    selected = collect_scope_files(
        scope_path=project_root,
        project_root=project_root,
        hyde_cfg=hyde_cfg,
        include_patterns=["**/*.py"],
        indexing_excludes=["**/.git/**", "**/config-only.py"],
        ignore_sources=["gitignore"] if gitignore_enabled else [],
    )
    expected = git_visible if gitignore_enabled else candidates
    assert set(selected) == {
        prefix + relative for relative in expected if relative != "config-only.py"
    }


@pytest.mark.parametrize(
    ("repository_kind", "exclude_nested"),
    [("ordinary", True), ("worktree", True), ("worktree", False)],
)
def test_map_scope_keeps_nested_repository_ignore_boundaries(
    tmp_path: Path, repository_kind: str, exclude_nested: bool
) -> None:
    project_root = tmp_path / "project"
    nested = project_root / "nested"
    for root in (project_root, nested):
        repository = (
            tmp_path / f"{root.name}-main" if repository_kind == "worktree" else root
        )
        repository.mkdir()
        run_git(["init", "-q"], cwd=repository).check_returncode()
        if repository_kind == "worktree":
            _add_linked_worktree(repository, root)
        for relative in ("source.py", "parent-only.py", "nested-only.py"):
            (root / relative).write_text("value = 1\n")
    parent_excludes = "parent-only.py\nnested-only.py\n"
    if exclude_nested:
        parent_excludes += "/nested/\n"
    _info_exclude(project_root).write_text(parent_excludes)
    (project_root / ".gitignore").write_text("/nested/gitignore-only.py\n")
    _info_exclude(nested).write_text("/nested-only.py\n")
    (nested / "gitignore-only.py").write_text("value = 1\n")
    selected = collect_scope_files(
        scope_path=project_root,
        project_root=project_root,
        hyde_cfg=HydeConfig.from_env(),
        include_patterns=["**/*.py"],
        indexing_excludes=["**/.git/**"],
        ignore_sources=["gitignore"],
    )
    expected = {"source.py"}
    if repository_kind == "ordinary" or not exclude_nested:
        expected.update(
            {"nested/source.py", "nested/parent-only.py", "nested/gitignore-only.py"}
        )
    assert set(selected) == expected
