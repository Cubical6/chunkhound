"""Resolve imports for research, keeping extra PHP hits out of normal coverage."""

import asyncio
from collections.abc import Iterable, Iterator, Set
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.core.utils.path_utils import get_relative_path_safe
from chunkhound.parsers.mappings.php_names import class_name_key
from chunkhound.services.research.shared.chunk_context_builder import get_chunk_text
from chunkhound.services.research.shared.import_resolver import (
    ImportResolution,
    ImportResolverService,
)
from chunkhound.services.research.shared.php_index_imports import (
    find_indexed_php_imports,
)
from chunkhound.utils.path_filter import normalize_path_filter, path_matches_filter


@dataclass
class ImportResolutionState:
    """Keep import reservations and extra evidence local to one research call."""

    today_paths: set[str] = field(default_factory=set)
    new_files: dict[str, list[dict]] = field(default_factory=dict)

    def extra_chunks(self) -> list[dict]:
        """Return extra evidence in the order files first yielded chunks."""
        return [chunk for chunks in self.new_files.values() for chunk in chunks]


def _eligible_paths(
    paths: Iterable[Path], base_dir: Path, path_filter: str | None
) -> Iterator[str]:
    """Yield in-scope paths without inspecting paths the caller will not use."""
    for path in paths:
        try:
            relative_path = get_relative_path_safe(path, base_dir).as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"Skipping import {path}: {exc}")
            continue
        if path_filter is None or path_matches_filter(relative_path, path_filter):
            yield relative_path


def _select_today_paths(
    paths: Iterator[str], selected: dict[str, None], max_files: int
) -> None:
    """Spend slots on distinct eligible paths before checking index coverage."""
    for path in paths:
        selected[path] = None
        if len(selected) >= max_files:
            break


def _select_gap_overflow(
    paths: Iterator[str],
    selected: dict[str, None],
    state: ImportResolutionState,
    overflow: dict[str, None],
    room: int,
) -> None:
    """Keep eligible imports left over from sources first found during gap filling."""
    for path in paths:
        if path in selected or path in state.today_paths or path in state.new_files:
            continue
        overflow[path] = None
        if len(overflow) >= room:
            break


async def _resolve_source(
    source: str, base_dir: Path, import_resolver: ImportResolverService
) -> list[ImportResolution]:
    """Read and resolve a source, skipping missing or unreadable files."""
    try:
        path = base_dir / source
        content = path.read_text(encoding="utf-8", errors="ignore")
        return await import_resolver.resolve_import_details(source, content, base_dir)
    except FileNotFoundError:
        logger.debug(f"File not found for import resolution: {source}")
    except Exception as exc:
        logger.warning(f"Import resolution failed for {source}: {exc}")
    return []


def _fetch_import_chunks(
    relative_path: str, provider: Any, default_score: float
) -> list[dict]:
    """Load indexed chunks in order with research scoring and revision data."""
    chunks: list[dict] = []
    try:
        file_record = provider.get_file_by_path(relative_path, as_model=False)
        if not file_record:
            logger.debug(f"Import file not indexed: {relative_path}")
            return chunks
        file_chunks = provider.get_chunks_by_file_id(file_record["id"], as_model=False)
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


def _reserve_new_paths(
    paths: Iterable[str],
    selected: dict[str, None],
    state: ImportResolutionState,
    counted: set[str],
    max_files: int,
) -> dict[str, None]:
    """Reserve extra paths without spending another slot on a known path."""
    reserved: dict[str, None] = {}
    for path in paths:
        if path in selected or path in state.new_files:
            continue
        if path in counted or len(counted) < max_files:
            counted.add(path)
            reserved[path] = None
    return reserved


def _has_reusable_today(
    state: ImportResolutionState, selected: dict[str, None]
) -> bool:
    """Check whether a previously counted normal path can return as extra evidence."""
    return not state.today_paths.issubset(selected)


async def _select_new_paths(
    composer_paths: Iterator[str],
    unresolved: list[str],
    selected: dict[str, None],
    state: ImportResolutionState,
    max_files: int,
    provider: Any,
    base_dir: Path,
    path_filter: str | None,
) -> dict[str, bool]:
    """Select Composer hits before index hits and mark which can retry by path."""
    counted = state.today_paths | selected.keys() | state.new_files.keys()
    reusable_today = _has_reusable_today(state, selected)
    if len(counted) >= max_files and not reusable_today:
        return {}

    composer = _reserve_new_paths(composer_paths, selected, state, counted, max_files)
    extra_paths = dict.fromkeys(composer, True)
    query = getattr(provider, "execute_query", None)
    if unresolved and callable(query) and (len(counted) < max_files or reusable_today):
        indexed_paths = await asyncio.to_thread(
            find_indexed_php_imports, query, base_dir, unresolved, path_filter
        )
        indexed = _reserve_new_paths(indexed_paths, selected, state, counted, max_files)
        for path in indexed:
            extra_paths.setdefault(path, False)
    return extra_paths


async def resolve_and_fetch_imports(
    chunks: list[dict],
    import_resolver: Any,
    db_services: Any,
    config: Any,
    path_filter: str | None = None,
    default_score: float = 0.3,
    import_state: ImportResolutionState | None = None,
    gap_only_sources: Set[str] = frozenset(),
) -> list[dict]:
    """Return normal import hits and record optional evidence separately.

    Resolve eligible normal hits before spending spare slots on extra hits.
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
    overflow: dict[str, None] = {}
    gap_room = 0
    reusable_today = False
    composer_new: list[Path] = []
    composer_names: set[str] = set()
    missed: list[str] = []
    for source in sources:
        can_overflow = import_state is not None and source in gap_only_sources
        if len(selected) >= max_files:
            if not gap_only_sources or (
                len(overflow) >= gap_room and not reusable_today
            ):
                break
            if not can_overflow:
                continue

        statements = await _resolve_source(source, base_dir, import_resolver)
        for statement in statements:
            result = statement.resolution
            lookup_only = len(selected) >= max_files and len(overflow) >= gap_room
            if import_state is not None:
                composer_new.extend(result.found_new)
                missed.extend(result.missed)
                # A late Composer name could hide an earlier miss without replacing
                # its evidence: only previously counted files can be handed over now.
                if not lookup_only:
                    composer_names.update(map(class_name_key, statement.composer_names))
            if lookup_only:
                continue

            paths = _eligible_paths(result.found_today, base_dir, normalized_filter)
            if len(selected) < max_files:
                _select_today_paths(paths, selected, max_files)
                if import_state is not None and len(selected) == max_files:
                    # Normal paths already taken in depth leave room for overflow.
                    gap_room = max_files - len(
                        selected.keys() - import_state.today_paths
                    )
                    reusable_today = _has_reusable_today(import_state, selected)
            if len(selected) < max_files:
                continue
            if not can_overflow or import_state is None:
                break
            if len(overflow) < gap_room:
                _select_gap_overflow(paths, selected, import_state, overflow, gap_room)
            if len(overflow) >= gap_room and not reusable_today:
                break

    extra_paths: dict[str, bool] = {}
    if import_state is not None:
        extra_paths = {
            path: True
            for path, hits in import_state.new_files.items()
            if not hits and path not in selected
        }
        extra_paths.update(dict.fromkeys(overflow, True))
        unresolved = [
            name for name in missed if class_name_key(name) not in composer_names
        ]
        extra_paths.update(
            await _select_new_paths(
                _eligible_paths(composer_new, base_dir, normalized_filter),
                unresolved,
                selected,
                import_state,
                max_files,
                provider,
                base_dir,
                normalized_filter,
            )
        )

    today: list[dict] = []
    for path in selected:
        today.extend(_fetch_import_chunks(path, provider, default_score))
    extra_count = 0
    if import_state is not None:
        import_state.today_paths.update(selected)
        for path in selected:
            if import_state.new_files.get(path) == []:
                del import_state.new_files[path]
        for path, retry_empty in extra_paths.items():
            hits = _fetch_import_chunks(path, provider, default_score)
            if hits:
                # A reservation that yielded no chunks must not set the handover order.
                import_state.new_files.pop(path, None)
            if hits or retry_empty:
                import_state.new_files[path] = hits
            extra_count += len(hits)
    logger.debug(
        f"Import resolution: fetched {len(today) + extra_count} chunks from "
        f"{len(selected.keys() | extra_paths.keys())} import files"
    )
    return today
