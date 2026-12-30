"""Resolve imports for research, keeping extra PHP hits out of normal coverage."""

import asyncio
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.core.utils.path_utils import get_relative_path_safe
from chunkhound.parsers.mappings.php_names import class_name_key
from chunkhound.services.research.shared.chunk_context_builder import get_chunk_text
from chunkhound.services.research.shared.php_index_imports import (
    find_indexed_php_imports,
)
from chunkhound.utils.path_filter import normalize_path_filter, path_matches_filter


def _select_resolved_paths(
    paths: Iterable[Path],
    selected: dict[str, None],
    base_dir: Path,
    path_filter: str | None,
    max_files: int,
) -> None:
    """Spend slots on distinct eligible paths before checking index coverage."""
    for path in paths:
        if len(selected) >= max_files:
            break
        try:
            relative_path = get_relative_path_safe(path, base_dir).as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"Skipping import {path}: {exc}")
            continue
        if path_filter is None or path_matches_filter(relative_path, path_filter):
            selected[relative_path] = None


def _fetch_import_chunks(
    paths: list[str], provider: Any, default_score: float
) -> list[dict]:
    """Load indexed chunks in order with research scoring and revision data."""
    chunks: list[dict] = []
    for relative_path in paths:
        try:
            file_record = provider.get_file_by_path(relative_path, as_model=False)
            if not file_record:
                logger.debug(f"Import file not indexed: {relative_path}")
                continue
            file_chunks = provider.get_chunks_by_file_id(
                file_record["id"], as_model=False
            )
            for chunk_result in file_chunks:
                # Provider rows contain file_id but may omit the source path.
                chunk = dict(chunk_result)
                chunk["file_path"] = relative_path
                chunk["content_hash"] = file_record.get("content_hash")
                chunk["content"] = get_chunk_text(chunk)
                chunk["rerank_score"] = default_score
                chunks.append(chunk)
        except Exception as exc:
            logger.warning(f"Failed to fetch chunks for import {relative_path}: {exc}")
    return chunks


async def resolve_and_fetch_imports(
    chunks: list[dict],
    import_resolver: Any,
    db_services: Any,
    config: Any,
    path_filter: str | None = None,
    default_score: float = 0.3,
    new_import_chunks: list[dict] | None = None,
) -> list[dict]:
    """Return existing import hits; collect extra PHP hits separately if requested.

    Resolve all eligible existing hits before spending spare slots on extra hits.
    Raises ValueError for invalid path filters, even without imports to resolve.
    """
    normalized_filter = normalize_path_filter(path_filter)
    if not import_resolver:
        return []

    provider = db_services.provider
    base_dir = provider.get_base_directory()
    max_files = config.import_resolution_max_files
    sources = dict.fromkeys(c["file_path"] for c in chunks if c.get("file_path"))
    selected: dict[str, None] = {}
    composer_new: list[Path] = []
    composer_names: set[str] = set()
    missed: list[str] = []
    for source in sources:
        if len(selected) >= max_files:
            break
        try:
            path = base_dir / source
            content = path.read_text(encoding="utf-8", errors="ignore")
            statements = await import_resolver.resolve_import_details(
                source, content, base_dir
            )
        except FileNotFoundError:
            logger.debug(f"File not found for import resolution: {source}")
            continue
        except Exception as exc:
            logger.warning(f"Import resolution failed for {source}: {exc}")
            continue

        for statement in statements:
            result = statement.resolution
            _select_resolved_paths(
                result.found_today, selected, base_dir, normalized_filter, max_files
            )
            composer_new.extend(result.found_new)
            composer_names.update(map(class_name_key, statement.composer_names))
            missed.extend(result.missed)

    today_count = len(selected)
    if new_import_chunks is not None:
        _select_resolved_paths(
            composer_new, selected, base_dir, normalized_filter, max_files
        )
        unresolved = [
            name for name in missed if class_name_key(name) not in composer_names
        ]
        query = getattr(provider, "execute_query", None)
        if len(selected) < max_files and unresolved and callable(query):
            indexed_paths = await asyncio.to_thread(
                find_indexed_php_imports, query, base_dir, unresolved, normalized_filter
            )
            for relative_path in indexed_paths:
                selected[relative_path] = None
                if len(selected) >= max_files:
                    break

    paths = list(selected)
    today = _fetch_import_chunks(paths[:today_count], provider, default_score)
    new = _fetch_import_chunks(paths[today_count:], provider, default_score)
    if new_import_chunks is not None:
        new_import_chunks.extend(new)
    logger.debug(
        f"Import resolution: fetched {len(today) + len(new)} chunks from "
        f"{len(paths)} import files"
    )
    return today
