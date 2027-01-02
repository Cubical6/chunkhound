"""Read and place optional import evidence without changing the existing selection."""

from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from chunkhound.core.types.common import ChunkType
from chunkhound.core.utils.chunk_utils import get_chunk_id
from chunkhound.llm_manager import LLMManager
from chunkhound.parsers.embedded_sql_detector import unescape_sql_string_content
from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.research.shared.changed_sources import current_changed_sources
from chunkhound.services.research.shared.chunk_context_builder import get_chunk_text
from chunkhound.services.research.shared.citation_manager import IMPORT_REFERENCE_KEY
from chunkhound.services.research.shared.evidence_ledger.clustered_extractor import (
    MAX_TOKENS_PER_CLUSTER,
    MIN_TOKENS_PER_CLUSTER,
)
from chunkhound.services.research.shared.file_reader import (
    BudgetedSourceExcerpt,
    FileReader,
)


@dataclass
class ImportEvidence:
    """Hold verified import chunks and their source contents apart from selection."""

    chunks_by_path: dict[str, list[dict]]
    contents: dict[str, str]


def _extra_files(
    selected: list[dict], files: dict[str, str], imports: list[dict]
) -> dict[str, list[dict]]:
    """Prepare clean copies only for files absent from the first selection."""
    excluded = set(files)
    excluded.update(
        path
        for chunk in selected
        if (path := chunk.get("file_path") or chunk.get("path"))
    )
    seen = {get_chunk_id(chunk) for chunk in selected}
    seen.discard(None)
    grouped: dict[str, list[dict]] = {}
    for chunk in imports:
        path = chunk.get("file_path") or chunk.get("path")
        chunk_id = get_chunk_id(chunk)
        if not path or path in excluded or chunk_id in seen:
            continue
        if chunk_id is not None:
            seen.add(chunk_id)
        copy = dict(chunk)
        if metadata := chunk.get("metadata"):
            copy["metadata"] = {
                key: value for key, value in metadata.items() if key != "constants"
            }
        grouped.setdefault(path, []).append(copy)
    return grouped


def _fits_group_limit(selection: int, added: int, largest: int) -> bool:
    """Keep optional evidence within the overall allowance for the selection."""
    if selection > MAX_TOKENS_PER_CLUSTER:
        return added * 10 <= selection
    total = selection + added
    return total < 2 * MIN_TOKENS_PER_CLUSTER or (
        total <= MAX_TOKENS_PER_CLUSTER and total - largest < MIN_TOKENS_PER_CLUSTER
    )


def _text_holds_chunk(text: str, chunk_text: str, embedded_sql: bool) -> bool:
    """Match stored text, allowing only known embedded query escapes."""
    return chunk_text in text or (
        embedded_sql and chunk_text in unescape_sql_string_content(text)
    )


def _chunk_was_read(excerpt: BudgetedSourceExcerpt, chunk: dict) -> bool:
    """Verify text in the whole file or in contiguous lines at its location."""
    chunk_text = get_chunk_text(chunk)
    embedded_sql = chunk.get("chunk_type") in (
        ChunkType.EMBEDDED_SQL,
        ChunkType.EMBEDDED_SQL.value,
    )
    if excerpt.line_spans is None:
        return _text_holds_chunk(excerpt, chunk_text, embedded_sql)
    start, end = chunk.get("start_line"), chunk.get("end_line")
    if start is None or end is None or end < start:
        return False

    lines: list[str] = []
    all_whole = True
    for number in range(start, end + 1):
        line = excerpt.source_lines.get(number)
        if line is None:
            return False
        text, whole = line
        lines.append(text)
        all_whole = all_whole and whole
    if _text_holds_chunk("\n".join(lines), chunk_text, embedded_sql):
        return True
    if not all_whole:
        return False

    # A parser can strip leading blank lines without advancing the reported start.
    number = end + 1
    while (line := excerpt.source_lines.get(number)) is not None:
        lines.append(line[0])
        number += 1
    return _text_holds_chunk("\n".join(lines), chunk_text, embedded_sql)


async def read_import_evidence(
    selected: list[dict],
    files: dict[str, str],
    imports: list[dict],
    reader: FileReader,
    llm_manager: LLMManager,
) -> ImportEvidence | None:
    """Read extra files without adding stale, shortened, or unverified evidence."""
    if not imports:
        return None
    grouped = _extra_files(selected, files, imports)
    if not grouped:
        return None

    pending = [chunk for chunks in grouped.values() for chunk in chunks]
    bytes_used = sum(len(content.encode("utf-8")) for content in files.values())
    token = current_changed_sources.set({})
    try:
        candidates = await reader.read_files_with_budget(
            chunks=pending,
            llm_manager=llm_manager,
            transient_bytes_used=bytes_used,
        )
    except Exception as exc:
        logger.warning(f"Could not read additional import evidence: {exc}")
        return None
    finally:
        changes = current_changed_sources.get()
        current_changed_sources.reset(token)

    drifted = {path for paths in (changes or {}).values() for path in paths}
    accepted: dict[str, str] = {}
    accepted_chunks: dict[str, list[dict]] = {}
    for path, content in candidates.items():
        chunks = grouped[path]
        if path in drifted or any(not chunk.get("content_hash") for chunk in chunks):
            continue
        if isinstance(content, BudgetedSourceExcerpt) and any(
            not _chunk_was_read(content, chunk) for chunk in chunks
        ):
            continue
        accepted[path] = content
        accepted_chunks[path] = chunks
    if not accepted:
        return None
    return ImportEvidence(chunks_by_path=accepted_chunks, contents=accepted)


def _section_body(content: str, chunks: list[dict]) -> str:
    """Render the text to measure, including repetition across overlapping chunks."""
    if isinstance(content, BudgetedSourceExcerpt) or not chunks:
        return content
    # Match the source bodies rendered by single-pass and map synthesis.
    return "\n\n".join(
        f"# Lines {chunk.get('start_line', '?')}-{chunk.get('end_line', '?')}\n"
        f"{chunk.get('content', '')}"
        for chunk in sorted(chunks, key=lambda match: match.get("start_line") or 0)
    )


def place_import_evidence(
    groups: list[ClusterGroup],
    chunks: list[dict],
    files: dict[str, str],
    evidence: ImportEvidence,
    estimate_tokens: Callable[[str], int],
) -> tuple[list[ClusterGroup], list[dict], dict[str, str]]:
    """Append imports to groups with room, without changing the original inputs."""
    if not groups:
        return groups, chunks, files

    chunks_by_path: dict[str, list[dict]] = {}
    for chunk in chunks:
        if (path := chunk.get("file_path")) in files:
            chunks_by_path.setdefault(path, []).append(chunk)
    sizes = {
        path: estimate_tokens(_section_body(content, chunks_by_path.get(path, [])))
        for path, content in files.items()
    }
    selection = sum(sizes.values())
    largest = max(sizes.values(), default=0)
    group_sizes = [sum(sizes[path] for path in group.files_content) for group in groups]
    placed_groups = list(groups)
    placed_chunks: list[dict] = []
    placed_files: dict[str, str] = {}
    added = 0
    for path, content in evidence.contents.items():
        imported_chunks = evidence.chunks_by_path[path]
        size = estimate_tokens(_section_body(content, imported_chunks))
        next_largest = max(largest, size)
        if not _fits_group_limit(selection, added + size, next_largest):
            continue
        smallest = min(range(len(groups)), key=group_sizes.__getitem__)
        if group_sizes[smallest] + size > MAX_TOKENS_PER_CLUSTER:
            continue

        group = placed_groups[smallest]
        placed_groups[smallest] = ClusterGroup(
            cluster_id=group.cluster_id,
            file_paths=[*group.file_paths, path],
            files_content={**group.files_content, path: content},
            # Keep the original group's share of the synthesis output budget.
            total_tokens=group.total_tokens,
        )
        reference = len(files) + len(placed_files) + 1
        placed_chunks.extend(
            {**chunk, IMPORT_REFERENCE_KEY: reference} for chunk in imported_chunks
        )
        placed_files[path] = content
        group_sizes[smallest] += size
        added += size
        largest = next_largest

    if not placed_files:
        return groups, chunks, files
    return placed_groups, chunks + placed_chunks, {**files, **placed_files}
