"""File reading utilities for deep research service.

This module provides token-budget-aware file reading functionality for the deep research service.
It handles:
- Reading files within token budgets
- Smart boundary expansion to complete function/class definitions
- Detection of fully read vs partial files
- Chunk range calculation with context expansion

The FileReader class is responsible for efficiently loading file contents while respecting
token limits and ensuring code completeness for better synthesis quality.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from chunkhound.core.types.common import Language
from chunkhound.core.utils.chunk_utils import get_chunk_id
from chunkhound.database_factory import DatabaseServices
from chunkhound.services.research.shared.changed_sources import (
    EXCERPT_SEPARATOR as _EXCERPT_SEPARATOR,
)
from chunkhound.services.research.shared.changed_sources import (
    read_diff_current_source,
    read_indexed_source,
)
from chunkhound.services.research.shared.chunk_range import (
    expand_to_natural_boundaries,
    get_chunk_expanded_range,
)
from chunkhound.services.research.shared.models import (
    FILE_CONTENT_TOKENS_MAX,
    TOKEN_BUDGET_PER_FILE,
)


def resolve_source_text(provider: Any, file_path: str) -> str | None:
    """Return full source text from a transient store or the filesystem."""
    getter = getattr(provider, "get_transient_file_content", None)
    if callable(getter):
        stored = getter(file_path)
        if isinstance(stored, str) and stored:
            return stored

    base_dir = provider.get_base_directory()
    path = Path(file_path) if Path(file_path).is_absolute() else base_dir / file_path
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        # Current working-tree context is optional beside authoritative
        # historical evidence. Files may be removed, replaced, or become
        # unreadable after indexing, so keep other sources usable.
        logger.warning(f"Unable to read source file {file_path}: {exc}")
    return None


async def resolve_source_text_async(provider: Any, file_path: str) -> str | None:
    """Load transient sources asynchronously (evicted web pages may refetch)."""
    getter = getattr(provider, "get_transient_file_content_async", None)
    if callable(getter):
        content = await getter(file_path)
        return content if isinstance(content, str) else None
    return resolve_source_text(provider, file_path)


async def read_matched_source(
    provider: Any,
    file_path: str,
    chunks: list[dict[str, Any]],
    *,
    diff_mode: bool = False,
) -> tuple[str | None, bool]:
    """Resolve matched evidence and indicate whether it is an indexed excerpt."""
    if not any("content_hash" in chunk for chunk in chunks):
        return await resolve_source_text_async(provider, file_path), False
    if diff_mode:
        live = read_diff_current_source(provider.get_base_directory, file_path, chunks)
        return live, False
    return read_indexed_source(provider.get_base_directory, file_path, chunks)


_LATER_DIFF_PART = re.compile(r" \(part (?:[2-9]|[1-9]\d+)\)$")

type _SnippetKey = tuple[str | None, int | str]
type _SnippetSpan = tuple[int | None, int | None]


class BudgetedSourceExcerpt(str):
    """Carry synthesis evidence and its line coverage through source partitioning."""

    line_spans: dict[str | None, list[tuple[int, int]]] | None
    snippet_spans: dict[_SnippetKey, _SnippetSpan | None]
    source_lines: dict[int, tuple[str, bool]]

    def __new__(
        cls,
        text: str,
        line_spans: dict[str | None, list[tuple[int, int]]] | None = None,
        snippet_spans: dict[_SnippetKey, _SnippetSpan | None] | None = None,
        source_lines: dict[int, tuple[str, bool]] | None = None,
    ) -> BudgetedSourceExcerpt:
        """Attach revision coverage; absent coverage denotes a whole current source."""
        excerpt = super().__new__(cls, text)
        excerpt.line_spans = line_spans
        excerpt.snippet_spans = snippet_spans if snippet_spans is not None else {}
        excerpt.source_lines = source_lines if source_lines is not None else {}
        return excerpt


@dataclass(frozen=True)
class _ExcerptSegment:
    """Describe a contribution while the budgeted excerpt is being assembled."""

    text: str
    start_line: int | None
    end_line: int | None
    revision: str | None
    line_format: Literal["web", "diff", "source"]
    snippet_key: _SnippetKey | None = None
    may_start_mid_line: bool = False


def _snippet_key(chunk: dict[str, Any]) -> _SnippetKey:
    """Identify a selected snippet without using its source text as a key."""
    identifier = get_chunk_id(chunk)
    if identifier is None:
        identifier = id(chunk)
    return chunk.get("source_revision"), identifier


def _snippet_line_format(chunk: dict[str, Any]) -> Literal["web", "diff"]:
    """Use the source line convention that assigned the snippet's bounds."""
    if chunk.get("language") in (Language.GIT_DIFF, Language.GIT_DIFF.value):
        return "diff"
    return "web"


def _diff_line_offsets(segment: _ExcerptSegment) -> list[int]:
    """Locate the first source character of each attributable new-side line."""
    offsets: list[int] = []
    offset = 0
    lines = segment.text.split("\n")
    for i, line in enumerate(lines):
        has_new_side_marker = line.startswith(("+", " "))
        if has_new_side_marker and (i != 0 or not segment.may_start_mid_line):
            if len(line) > 1 or i < len(lines) - 1:
                offsets.append(offset + 1)
        offset += len(line) + 1

    start, end = segment.start_line, segment.end_line
    if segment.may_start_mid_line and start is not None and end is not None:
        advertised_lines = end - start + 1
        # A deletion-only part can be anchored to one line, but cannot span
        # multiple lines. A wider range can prove the leading fragment is new-side.
        if advertised_lines > 1 and advertised_lines == len(offsets) + 1:
            offsets.insert(0, int(lines[0].startswith(("+", " "))))
    return offsets


def _source_line_offsets(segment: _ExcerptSegment) -> list[int]:
    """Locate source text before applying any character or token cut."""
    if segment.line_format == "diff":
        return _diff_line_offsets(segment)
    if segment.line_format == "source":
        length = len(segment.text)
        return [0] + [
            i + 1
            for i, char in enumerate(segment.text)
            if char == "\n" and i + 1 < length
        ]
    offsets = []
    offset = 0
    for line in segment.text.splitlines(keepends=True):
        offsets.append(offset)
        offset += len(line)
    return offsets


def _covered_span(segment: _ExcerptSegment, limit: int) -> _SnippetSpan | None:
    """Anchor a cut to the end of the snippet, using its start only as a fallback."""
    if not limit:
        return None
    start, end = segment.start_line, segment.end_line
    if (
        start is not None
        and end is not None
        and limit == len(segment.text)
        and segment.line_format != "diff"
    ):
        return start, end
    offsets = _source_line_offsets(segment)
    seen = bisect_left(offsets, limit)
    if not seen:
        return None
    if end is None:
        return start, start + seen - 1 if start is not None else None
    if start is None:
        start = end - len(offsets) + 1
    last = end - (len(offsets) - seen)
    return (start, last) if last >= start else None


def _record_source_lines(
    source_lines: dict[int, tuple[str, bool]], segment: _ExcerptSegment, limit: int
) -> None:
    """Keep the best surviving coverage of each current source line."""
    if segment.line_format != "source" or segment.start_line is None or not limit:
        return
    lines = segment.text[:limit].split("\n")
    last_is_whole = limit == len(segment.text) or segment.text[limit] == "\n"
    for i, text in enumerate(lines):
        whole = i < len(lines) - 1 or last_is_whole
        number = segment.start_line + i
        previous = source_lines.get(number)
        if previous is None or (whole, len(text)) > (previous[1], len(previous[0])):
            source_lines[number] = (text, whole)


def _record_surviving_spans(
    spans: dict[str | None, list[tuple[int, int]]],
    snippet_spans: dict[_SnippetKey, _SnippetSpan | None],
    source_lines: dict[int, tuple[str, bool]],
    section: str,
    segments: list[_ExcerptSegment],
) -> None:
    """Record coverage from a final prefix without counting inserted separators."""
    offset = 0
    for segment in segments:
        if offset >= len(section):
            break
        length = len(segment.text)
        limit = min(length, len(section) - offset)
        covered = _covered_span(segment, limit)
        _record_source_lines(source_lines, segment, limit)
        offset += length + len(_EXCERPT_SEPARATOR)
        if segment.snippet_key is not None:
            snippet_spans[segment.snippet_key] = covered
        if covered is not None:
            start, end = covered
            if start is not None and end is not None:
                spans.setdefault(segment.revision, []).append((start, end))


def _merge_line_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Combine overlapping and adjacent coverage without filling gaps."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def chunks_for_source_footer(
    chunks: list[dict[str, Any]], files: dict[str, str]
) -> list[dict[str, Any]]:
    """Clip selected ranges to the same revision's evidence without mutating inputs."""
    listed: list[dict[str, Any]] = []
    for chunk in chunks:
        excerpt = files.get(chunk.get("file_path") or chunk.get("path", ""))
        if not isinstance(excerpt, BudgetedSourceExcerpt):
            listed.append(chunk)
            continue
        revision = chunk.get("source_revision")
        if excerpt.line_spans is None:
            if revision is None:
                listed.append(chunk)
            continue
        start: int | None = chunk.get("start_line")
        end: int | None = chunk.get("end_line")
        key = _snippet_key(chunk)
        if key in excerpt.snippet_spans:
            covered = excerpt.snippet_spans[key]
            if covered is not None:
                listed.append(_with_source_span(chunk, covered))
            continue
        if start is None and end is None:
            continue
        first, last = start, end
        if start is None or end is None:
            text = chunk.get("content") or chunk.get("code") or ""
            segment = _ExcerptSegment(
                text, start, end, revision, _snippet_line_format(chunk)
            )
            inferred = _covered_span(segment, len(text))
            if inferred is not None:
                first, last = inferred
            else:
                first = last = start if start is not None else end
        if first is None or last is None:
            continue
        for span_start, span_end in excerpt.line_spans.get(revision, []):
            clipped_start, clipped_end = max(first, span_start), min(last, span_end)
            if clipped_start <= clipped_end:
                listed.append(_with_source_span(chunk, (clipped_start, clipped_end)))
    return listed


def _with_source_span(chunk: dict[str, Any], span: _SnippetSpan) -> dict[str, Any]:
    """Copy the surviving range without inventing a missing bound."""
    return {
        **chunk,
        "start_line": span[0] if chunk.get("start_line") is not None else None,
        "end_line": span[1] if chunk.get("end_line") is not None else None,
    }


async def read_transient_sources_with_budget(
    provider: Any,
    chunks: list[dict[str, Any]],
    llm_manager: Any,
    max_tokens: int | None,
    *,
    transient_bytes_used: int = 0,
) -> dict[str, str] | None:
    """Retain bounded selected evidence, not the fetched corpus, for synthesis.

    Only providers explicitly advertising a byte budget opt in. Large sources
    contribute the actual matching chunk text rather than a prefix of the page
    or an unbounded line (a whole page may be a single line). Source loading
    verifies that refetched content still matches the searched revision.
    """
    byte_budget = getattr(provider, "transient_source_budget_bytes", None)
    if not isinstance(byte_budget, int) or byte_budget <= 0:
        return None
    byte_budget -= transient_bytes_used
    if byte_budget <= 0:
        return {}
    llm = llm_manager.get_utility_provider()
    source_available = getattr(provider, "is_transient_source_available", None)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for chunk in chunks:
        path = chunk.get("file_path") or chunk.get("path")
        if path and (not callable(source_available) or source_available(path)):
            grouped.setdefault(path, []).append(chunk)
    contents: dict[str, str] = {}
    remaining_tokens = max_tokens
    source_selector = getattr(provider, "transient_chunks_are_source", False)

    def is_authoritative_source(chunk: dict[str, Any]) -> bool:
        if callable(source_selector):
            return bool(source_selector(chunk))
        return bool(source_selector)

    def selected_excerpt(
        matches: list[dict[str, Any]], max_chars: int
    ) -> tuple[str, list[_ExcerptSegment]]:
        """Join authoritative snippets and locate their contributions."""
        pieces: list[str] = []
        segments: list[_ExcerptSegment] = []
        remaining_chars = max_chars
        for match in matches:
            text = match.get("content") or match.get("code") or ""
            piece = text[:remaining_chars]
            if piece:
                line_format = _snippet_line_format(match)
                pieces.append(piece)
                segments.append(
                    _ExcerptSegment(
                        text,
                        match.get("start_line"),
                        match.get("end_line"),
                        match.get("source_revision"),
                        line_format,
                        _snippet_key(match),
                        line_format == "diff"
                        and bool(_LATER_DIFF_PART.search(match.get("symbol") or "")),
                    )
                )
                remaining_chars -= len(piece) + len(_EXCERPT_SEPARATOR)
            if remaining_chars <= 0:
                break
        return _EXCERPT_SEPARATOR.join(pieces)[:max_chars], segments

    def current_source_excerpt(
        source: str,
        matches: list[dict[str, Any]],
        file_path: str,
        max_chars: int,
    ) -> tuple[str, list[_ExcerptSegment]]:
        """Join expanded working-tree snippets and locate their contributions."""
        lines = source.split("\n")
        pieces: list[str] = []
        segments: list[_ExcerptSegment] = []
        for match in matches:
            unlocated = (
                match.get("start_line") is None and match.get("end_line") is None
            )
            start_line = match.get("start_line", 1)
            end_line = match.get("end_line", start_line)
            if start_line is None:
                start_line = end_line if end_line is not None else 1
            if end_line is None:
                end_line = start_line
            expanded_start, expanded_end = expand_to_natural_boundaries(
                lines, start_line, end_line, match, file_path
            )
            if expanded_start == 0 and expanded_end == 0:
                continue
            piece = "\n".join(lines[max(0, expanded_start - 1) : expanded_end])
            pieces.append(piece)
            segments.append(
                _ExcerptSegment(
                    piece,
                    expanded_start,
                    expanded_end - (lines[expanded_end - 1] == ""),
                    None,
                    "source",
                    _snippet_key(match) if unlocated else None,
                )
            )
        return _EXCERPT_SEPARATOR.join(pieces)[:max_chars], segments

    for path, matches in grouped.items():
        if byte_budget <= 0 or (remaining_tokens is not None and remaining_tokens <= 0):
            break
        per_file = min(byte_budget, 64_000)
        max_chars = per_file // 4
        authoritative_matches = [
            match for match in matches if is_authoritative_source(match)
        ]
        current_matches = [
            match for match in matches if not is_authoritative_source(match)
        ]
        # Snippets with the same advertised range can survive different cuts.
        snippet_spans: dict[_SnippetKey, _SnippetSpan | None] = {
            _snippet_key(match): None for match in authoritative_matches
        }
        historical_segments: list[_ExcerptSegment] = []
        current_segments: list[_ExcerptSegment] = []
        segments: list[_ExcerptSegment] = []
        mixed_evidence = False
        whole_source = False
        if authoritative_matches:
            # Git history results already contain the requested revision's diff
            # hunks. They are authoritative evidence: consulting the working
            # tree here could substitute newer code or lose deleted files.
            if current_matches:
                # A path can contain changed lines from the diff and unchanged
                # DB matches elsewhere. Preserve both revisions explicitly:
                # historical matches use their returned hunks, while DB matches
                # get context from the current source rather than stale index
                # snippets. Split the per-file budget so neither source crowds
                # the other out.
                historical_label = "[Historical diff evidence]\n"
                current_label = "[Current working-tree evidence]\n"
                section_separator = "\n\n"
                label_chars = (
                    len(historical_label) + len(current_label) + len(section_separator)
                )
                evidence_chars = max(0, max_chars - label_chars)
                historical, historical_segments = selected_excerpt(
                    authoritative_matches, evidence_chars // 2
                )
                source, _ = await read_matched_source(
                    provider, path, current_matches, diff_mode=True
                )
                current, current_segments = (
                    current_source_excerpt(
                        source,
                        current_matches,
                        path,
                        evidence_chars - len(historical),
                    )
                    if source
                    else ("", [])
                )
                if historical and current:
                    mixed_evidence = True
                    excerpt = (
                        f"{historical_label}{historical}"
                        f"{section_separator}{current_label}{current}"
                    )[:max_chars]
                elif historical:
                    excerpt, segments = selected_excerpt(
                        authoritative_matches, max_chars
                    )
                else:
                    excerpt, segments = current[:max_chars], current_segments
                del source
            else:
                excerpt, segments = selected_excerpt(authoritative_matches, max_chars)
        else:
            # DB results in a mixed diff+DB search are ordinary current-source
            # matches. Read their source normally instead of treating the small
            # search snippets as historical diff hunks.
            source, _ = await read_matched_source(
                provider, path, current_matches, diff_mode=True
            )
            if not source:
                continue
            # Four bytes per Unicode code point is a conservative UTF-8 bound.
            whole_source = len(source) * 4 <= per_file
            if whole_source:
                excerpt = source
                segments = [_ExcerptSegment(source, 1, None, None, "source")]
            else:
                excerpt, segments = current_source_excerpt(
                    source, matches, path, max_chars
                )
            del source
        if remaining_tokens is not None:

            def truncate_to_tokens(text: str, token_limit: int) -> str:
                """Keep the longest prefix that fits the token allowance."""
                low, high = 0, len(text)
                while low < high:
                    middle = (low + high + 1) // 2
                    if llm.estimate_tokens(text[:middle]) <= token_limit:
                        low = middle
                    else:
                        high = middle - 1
                return text[:low]

            if mixed_evidence:
                labels = historical_label + current_label + section_separator
                label_tokens = llm.estimate_tokens(labels)
                if label_tokens > remaining_tokens:
                    excerpt = ""
                else:
                    evidence_tokens = remaining_tokens - label_tokens
                    historical_tokens = evidence_tokens // 2
                    current_tokens = evidence_tokens - historical_tokens
                    historical = truncate_to_tokens(historical, historical_tokens)
                    current = truncate_to_tokens(current, current_tokens)
                    excerpt = (
                        f"{historical_label}{historical}"
                        f"{section_separator}{current_label}{current}"
                    )
            else:
                original_length = len(excerpt)
                excerpt = truncate_to_tokens(excerpt, remaining_tokens)
                whole_source = whole_source and len(excerpt) == original_length
        if excerpt:
            spans: dict[str | None, list[tuple[int, int]]] = {}
            source_lines: dict[int, tuple[str, bool]] = {}
            if mixed_evidence:
                _record_surviving_spans(
                    spans, snippet_spans, source_lines, historical, historical_segments
                )
                _record_surviving_spans(
                    spans, snippet_spans, source_lines, current, current_segments
                )
            elif not whole_source:
                _record_surviving_spans(
                    spans, snippet_spans, source_lines, excerpt, segments
                )
            line_spans = {
                revision: _merge_line_spans(ranges)
                for revision, ranges in spans.items()
            }
            contents[path] = BudgetedSourceExcerpt(
                excerpt,
                None if whole_source else line_spans,
                snippet_spans,
                source_lines,
            )
            byte_budget -= len(excerpt.encode("utf-8"))
            if remaining_tokens is not None:
                remaining_tokens -= llm.estimate_tokens(excerpt)
    if chunks and not contents:
        raise RuntimeError(
            "No readable transient source evidence within the synthesis budget"
        )
    return contents


class FileReader:
    """Handles token-budget-aware file reading for deep research."""

    def __init__(self, db_services: DatabaseServices):
        """Initialize file reader.

        Args:
            db_services: Database services bundle for accessing file paths
        """
        self._db_services = db_services

    async def read_files_with_budget(
        self,
        chunks: list[dict[str, Any]],
        llm_manager: Any,
        max_tokens: int | None = None,
        *,
        transient_bytes_used: int = 0,
    ) -> dict[str, str]:
        """Read files containing chunks within optional token budget.

        When max_tokens is None (default), reads all files without budget constraint.
        Use this after elbow detection has already filtered chunks by relevance.

        Args:
            chunks: List of chunks
            llm_manager: LLM manager for token estimation
            max_tokens: Maximum tokens for file contents (None = unlimited)
            transient_bytes_used: Bytes retained by a preceding transient read

        Returns:
            Dictionary mapping file paths to contents
        """
        transient = await read_transient_sources_with_budget(
            self._db_services.provider,
            chunks,
            llm_manager,
            max_tokens,
            transient_bytes_used=transient_bytes_used,
        )
        if transient is not None:
            return transient

        # Group chunks by file
        files_to_chunks: dict[str, list[dict[str, Any]]] = {}
        for chunk in chunks:
            file_path = chunk.get("file_path") or chunk.get("path", "")
            if file_path:
                if file_path not in files_to_chunks:
                    files_to_chunks[file_path] = []
                files_to_chunks[file_path].append(chunk)

        budget_limit = max_tokens  # None means unlimited

        # Read files with budget (track total tokens per algorithm spec)
        file_contents: dict[str, str] = {}
        total_tokens = 0
        llm = llm_manager.get_utility_provider()

        for file_path, file_chunks in files_to_chunks.items():
            # Check if we've hit the overall token limit (skip if unlimited)
            if budget_limit is not None and total_tokens >= budget_limit:
                logger.debug(
                    f"Reached token limit ({budget_limit:,}), stopping file reading"
                )
                break

            try:
                content, from_index = await read_matched_source(
                    self._db_services.provider, file_path, file_chunks
                )
                if content is None:
                    logger.warning(f"File not found: {file_path}")
                    continue

                # Calculate token budget for this file (capped to prevent bloat)
                num_chunks = len(file_chunks)
                raw_budget = TOKEN_BUDGET_PER_FILE * num_chunks
                budget = min(raw_budget, FILE_CONTENT_TOKENS_MAX)

                # Estimate tokens
                estimated_tokens = llm.estimate_tokens(content)

                if from_index or estimated_tokens <= budget:
                    # Indexed excerpts need no line slicing; check overall budget.
                    if (
                        budget_limit is None
                        or total_tokens + estimated_tokens <= budget_limit
                    ):
                        file_contents[file_path] = content
                        total_tokens += estimated_tokens
                    else:
                        # Truncate to fit within overall limit
                        remaining_tokens = budget_limit - total_tokens
                        if remaining_tokens > 500:  # Only include if meaningful
                            chars_to_include = remaining_tokens * 4
                            file_contents[file_path] = content[:chars_to_include]
                            total_tokens = budget_limit
                        break
                else:
                    # File too large, extract chunks with smart boundary detection
                    chunk_contents = []
                    lines = content.split("\n")  # Pre-split for all chunks in this file

                    for chunk in file_chunks:
                        start_line = chunk.get("start_line", 1)
                        end_line = chunk.get("end_line", 1)

                        # Use smart boundary detection to expand to complete functions/classes
                        expanded_start, expanded_end = expand_to_natural_boundaries(
                            lines, start_line, end_line, chunk, file_path
                        )

                        if expanded_start == 0 and expanded_end == 0:
                            logger.warning(
                                f"Skipping chunk with invalid boundaries in {file_path}: "
                                f"start_line={start_line}, end_line={end_line} "
                                f"(file has {len(lines)} lines)"
                            )
                            continue  # (0,0) = out-of-bounds chunk; skip rather than emit garbled slice

                        # Store expanded range in chunk for later deduplication
                        chunk["expanded_start_line"] = expanded_start
                        chunk["expanded_end_line"] = expanded_end

                        # Extract chunk with smart boundaries (convert 1-indexed to 0-indexed)
                        start_idx = max(0, expanded_start - 1)
                        end_idx = min(len(lines), expanded_end)

                        chunk_with_context = "\n".join(lines[start_idx:end_idx])
                        chunk_contents.append(chunk_with_context)

                    combined_chunks = _EXCERPT_SEPARATOR.join(chunk_contents)
                    chunk_tokens = llm.estimate_tokens(combined_chunks)

                    # Check against overall token limit (skip if unlimited)
                    if (
                        budget_limit is None
                        or total_tokens + chunk_tokens <= budget_limit
                    ):
                        file_contents[file_path] = combined_chunks
                        total_tokens += chunk_tokens
                    else:
                        # Truncate to fit
                        remaining_tokens = budget_limit - total_tokens
                        if remaining_tokens > 500:
                            chars_to_include = remaining_tokens * 4
                            file_contents[file_path] = combined_chunks[
                                :chars_to_include
                            ]
                            total_tokens = budget_limit
                        break

            except Exception as e:
                logger.warning(f"Failed to read file {file_path}: {e}")
                continue

        # FAIL-FAST: Validate that at least some files were loaded if chunks were provided
        # This prevents silent data loss where searches find chunks but synthesis gets no code
        if chunks and not file_contents:
            budget_desc = (
                "unlimited" if budget_limit is None else f"{budget_limit:,} tokens"
            )
            raise RuntimeError(
                f"DATA LOSS DETECTED: Found {len(chunks)} chunks across {len(files_to_chunks)} files "
                f"but failed to read ANY file contents. "
                f"Possible causes: "
                f"(1) Token budget exhausted ({budget_desc}), "
                f"(2) Files not found on disk or in the transient store, "
                f"(3) All file read operations failed. "
                f"Check logs above for file-specific errors."
            )

        limit_desc = "unlimited" if budget_limit is None else f"{budget_limit:,}"
        logger.debug(
            f"File reading complete: Loaded {len(file_contents)} files with {total_tokens:,} tokens "
            f"(limit: {limit_desc})"
        )
        return file_contents

    def is_file_fully_read(self, file_content: str) -> bool:
        """Detect if file_content is full file vs partial chunks.

        Heuristic: Partial reads have "..." separator between chunks.

        Args:
            file_content: Content from file_contents dict

        Returns:
            True if full file was read, False if partial chunks
        """
        return "\n\n...\n\n" not in file_content

    def get_chunk_expanded_range(self, chunk: dict[str, Any]) -> tuple[int, int]:
        """Delegate to shared chunk_range.get_chunk_expanded_range."""
        return get_chunk_expanded_range(chunk, self._db_services)
