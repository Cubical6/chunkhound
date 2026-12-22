from __future__ import annotations

from pathlib import Path
from re import Pattern

from chunkhound.code_mapper.models import HydeConfig


def _lower_extension(path: str) -> str:
    directory, slash, name = path.rpartition("/")
    stem, dot, extension = name.rpartition(".")
    return f"{directory}{slash}{stem}{dot}{extension.lower()}" if dot else path


def _compile_path_pattern(
    pattern: str, cache: dict[str, Pattern[str]]
) -> list[Pattern[str] | None]:
    from chunkhound.utils.file_patterns import compile_pattern

    return [
        None if segment == "**" else compile_pattern(segment, cache)
        for segment in pattern.split("/")
    ]


def _match_path_segments(pattern: list[Pattern[str] | None], path: list[str]) -> bool:
    end = len(path)
    reachable = {0}
    for segment in pattern:
        if segment is None:  # ** spans zero or more segments.
            reachable = set(range(min(reachable), end + 1))
        else:
            reachable = {
                pos + 1 for pos in reachable if pos < end and segment.match(path[pos])
            }
        if not reachable:
            return False
    return end in reachable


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
            walk_directory_tree,
        )
        from chunkhound.utils.ignore_engine import build_repo_aware_ignore_engine

        if include_patterns is None:
            include_patterns = list(IndexingConfig().include)
        root_prefix = f"{project_root.as_posix()}/"
        cleaned_includes = [
            pattern.removeprefix(root_prefix).removeprefix("./").removeprefix("/")
            for pattern in include_patterns
        ]
        patterns = normalize_include_patterns(cleaned_includes)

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

        filters: list[tuple[list[Pattern[str] | None], list[Pattern[str] | None]]] = []
        if anchored:
            cache: dict[str, Pattern[str]] = {}
            for original, cleaned in zip(
                include_patterns, cleaned_includes, strict=True
            ):
                pattern = cleaned if "/" in original else f"**/{cleaned}"
                filters.append(
                    (
                        _compile_path_pattern(pattern, cache),
                        _compile_path_pattern(_lower_extension(pattern), cache),
                    )
                )

        selected: list[Path] = []
        for path in files:
            try:
                rel = path.relative_to(project_root)
            except ValueError:
                continue
            if anchored:
                text = rel.as_posix()
                segments = text.split("/")
                folded = _lower_extension(text).split("/")
                if not any(
                    _match_path_segments(raw, segments)
                    or _match_path_segments(lower, folded)
                    for raw, lower in filters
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
