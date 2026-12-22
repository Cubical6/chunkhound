from __future__ import annotations

from pathlib import Path
from re import Pattern

from chunkhound.code_mapper.models import HydeConfig


def _lower_extension(path: str) -> str:
    directory, slash, name = path.rpartition("/")
    stem, dot, extension = name.rpartition(".")
    return f"{directory}{slash}{stem}{dot}{extension.lower()}" if dot else path


def collect_scope_files(
    *,
    scope_path: Path,
    project_root: Path,
    hyde_cfg: HydeConfig,
    include_patterns: list[str] | None = None,
    indexing_excludes: list[str] | None = None,
    ignore_sources: list[str] | None = None,
    gitignore_backend: str = "python",
    workspace_root_only_gitignore: bool | None = None,
) -> list[str]:
    """Collect file paths within the scope, relative to project_root.

    This is filesystem-only and intentionally lightweight.
    """
    try:
        from chunkhound.core.config.indexing_config import IndexingConfig
        from chunkhound.utils.file_patterns import (
            normalize_include_patterns,
            should_include_file,
            walk_directory_tree,
        )
        from chunkhound.utils.ignore_engine import build_repo_aware_ignore_engine

        if include_patterns is None:
            include_patterns = list(IndexingConfig().include)
        patterns = normalize_include_patterns(list(include_patterns))

        if indexing_excludes is None:
            indexing_excludes = IndexingConfig().get_effective_config_excludes()

        if ignore_sources is None:
            ignore_sources = ["gitignore"]

        # Map needs Git-aware pruning, including repository-local excludes.
        sources = [*ignore_sources, "map_scope"]

        ignore_engine = build_repo_aware_ignore_engine(
            root=project_root,
            sources=sources,
            config_exclude=list(indexing_excludes),
            backend=gitignore_backend,
            workspace_root_only_gitignore=workspace_root_only_gitignore,
        )

        max_files = hyde_cfg.max_scope_files if hyde_cfg.max_scope_files > 0 else None
        anchored = any(
            "/" in pattern.removeprefix("**/") for pattern in include_patterns
        )
        files, _ = walk_directory_tree(
            scope_path,
            project_root,
            [*patterns, "**/*"] if anchored else patterns,
            [],
            {project_root: []},
            ignore_engine=ignore_engine,
            max_files=None if anchored else max_files,
        )

        filter_patterns: list[str] = []
        if anchored:
            for original in include_patterns:
                pattern = _lower_extension(original)
                filter_patterns.append(pattern)
                if "/**/" in pattern:
                    filter_patterns.append(pattern.replace("/**/", "/"))

        cache: dict[str, Pattern[str]] = {}
        selected: list[Path] = []
        for path in files:
            try:
                rel = path.relative_to(project_root)
            except ValueError:
                continue
            if filter_patterns and not should_include_file(
                project_root / _lower_extension(rel.as_posix()),
                project_root,
                filter_patterns,
                cache,
            ):
                continue
            selected.append(rel)
        if anchored:
            selected.sort()
            selected = selected[:max_files]
        file_paths = [rel.as_posix() for rel in selected]
    except (ImportError, OSError):
        file_paths = []

    return file_paths
