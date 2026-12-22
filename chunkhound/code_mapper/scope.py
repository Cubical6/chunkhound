from __future__ import annotations

from pathlib import Path
from re import Pattern, split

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
            compile_pattern,
            normalize_include_patterns,
            walk_directory_tree,
        )
        from chunkhound.utils.ignore_engine import build_repo_aware_ignore_engine

        if include_patterns is None:
            include_patterns = list(IndexingConfig().include)
        cleaned_includes = [
            pattern.removeprefix("./").removeprefix("/") for pattern in include_patterns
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

        filters: list[tuple[Pattern[str], Pattern[str]]] = []
        if anchored:
            cache: dict[str, Pattern[str]] = {}
            for original, cleaned in zip(
                include_patterns, cleaned_includes, strict=True
            ):
                pattern = f"/{cleaned}" if "/" in original else f"/**/{cleaned}"
                first, *rest = split(r"(?:/\*\*)+/", pattern)
                variants = [first]
                for part in rest:
                    variants = [
                        prefix + separator + part
                        for prefix in variants
                        for separator in ("/**/", "/")
                    ]
                filters.extend(
                    (
                        compile_pattern(p, cache),
                        compile_pattern(_lower_extension(p), cache),
                    )
                    for p in variants
                )

        selected: list[Path] = []
        for path in files:
            try:
                rel = path.relative_to(project_root)
            except ValueError:
                continue
            if anchored:
                text = "/" + rel.as_posix()
                folded = _lower_extension(text)
                if not any(
                    raw.match(text) or lower.match(folded) for raw, lower in filters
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
