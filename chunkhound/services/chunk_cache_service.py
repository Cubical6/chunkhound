"""Chunk caching service for chunk comparison by content and position."""

import json
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from itertools import pairwise

from chunkhound.core.models.chunk import Chunk
from chunkhound.core.utils.embedding_utils import format_chunk_for_embedding
from chunkhound.utils.normalization import normalize_content


@dataclass
class ChunkDiff:
    """Represent the persisted rows to keep, refresh, insert, or delete."""

    unchanged: list[Chunk]
    moved: list[Chunk]  # Fresh row values carrying the stored id
    added: list[Chunk]
    deleted: list[Chunk]


def _position_key(chunk: Chunk) -> tuple[object, ...]:
    """Identify chunks by the position and normalized code used by legacy updates."""
    return (
        normalize_content(chunk.code),
        chunk.start_line,
        chunk.end_line,
        chunk.start_byte,
        chunk.end_byte,
    )


def _embed_text(chunk: Chunk) -> str:
    """Identify embedding input without the path shared by the whole file."""
    metadata = chunk.metadata or {}
    return format_chunk_for_embedding(
        code=chunk.code,
        language=chunk.language.value if chunk.language else None,
        constants=metadata.get("constants"),
        rule_target=metadata.get("rule_target"),
    )


def _raw_key(chunk: Chunk) -> tuple[object, ...]:
    """Identify raw input for vectors stored without metadata."""
    return chunk.code, chunk.language


def _row_key(chunk: Chunk) -> tuple[object, ...]:
    """Identify a row by the values that would be written on a fresh index."""
    return (
        chunk.code,
        chunk.symbol or "",
        chunk.chunk_type,
        chunk.start_line,
        chunk.end_line,
        chunk.start_byte,
        chunk.end_byte,
        chunk.language,
        json.dumps(chunk.metadata or {}, sort_keys=True),
    )


_POSITION_COLUMN_BITS = 32
_MISSING_BYTE_OFFSET = (1 << _POSITION_COLUMN_BITS) - 1
_RADIX_BITS = 8
_RADIX_SIZE = 1 << _RADIX_BITS


def _position_number(chunk: Chunk) -> int:
    """Order chunks by line and byte, with missing bytes last on each line."""
    offset = chunk.start_byte if chunk.start_byte is not None else _MISSING_BYTE_OFFSET
    return (chunk.start_line << _POSITION_COLUMN_BITS) | offset


def _in_file_order(chunks: list[Chunk]) -> list[Chunk]:
    """Order rows stably in linear time using their bounded position columns."""
    keyed = [(_position_number(chunk), chunk) for chunk in chunks]
    if all(left[0] <= right[0] for left, right in pairwise(keyed)):
        return chunks

    # Persisted positions are nonnegative integers of fixed width. Bucket
    # by successive digits rather than comparing arbitrary pairs of rows.
    for shift in range(0, 2 * _POSITION_COLUMN_BITS, _RADIX_BITS):
        buckets: list[list[tuple[int, Chunk]]] = [[] for _ in range(_RADIX_SIZE)]
        for item in keyed:
            digit = (item[0] >> shift) & (_RADIX_SIZE - 1)
            buckets[digit].append(item)
        keyed = [item for bucket in buckets for item in bucket]
    return [chunk for _, chunk in keyed]


def _pair_by_key(
    incoming: list[Chunk],
    stored: list[Chunk],
    key: Callable[[Chunk], tuple[object, ...] | str],
) -> tuple[list[tuple[Chunk, Chunk]], list[Chunk], list[Chunk]]:
    """Pair rows one-to-one and keep unpaired rows in their original order."""
    if not incoming or not stored:
        return [], incoming, stored

    buckets: dict[tuple[object, ...] | str, deque[int]] = defaultdict(deque)
    for index, chunk in enumerate(stored):
        buckets[key(chunk)].append(index)

    pairs = []
    unmatched = []
    used = set()
    for chunk in incoming:
        candidates = buckets.get(key(chunk))
        if not candidates:
            unmatched.append(chunk)
            continue
        index = candidates.popleft()
        used.add(index)
        pairs.append((chunk, stored[index]))
    return pairs, unmatched, [row for i, row in enumerate(stored) if i not in used]


def _reserve_in_place_rows(
    incoming: list[Chunk], stored: list[Chunk]
) -> tuple[list[Chunk], list[Chunk]]:
    """Reserve exactly the rows the previous update algorithm would keep."""
    slots = Counter(map(_position_key, incoming))
    reserved = []
    remaining = []
    # Main popped from the end of each bucket. Keep the same rows before
    # preferring exact matches so duplicates cannot lose a vector main kept.
    for chunk in reversed(stored):
        key = _position_key(chunk)
        if slots[key] > 0:
            slots[key] -= 1
            reserved.append(chunk)
        else:
            remaining.append(chunk)
    reserved.reverse()
    remaining.reverse()
    return reserved, remaining


def _with_stored_id(incoming: Chunk, stored: Chunk) -> Chunk:
    """Carry the persisted identity onto a row with fresh values."""
    assert stored.id is not None
    return incoming.with_id(stored.id)


def _match_in_place(incoming: list[Chunk], stored: list[Chunk]) -> ChunkDiff:
    """Protect legacy in-place matches before permitting moves or splitting."""
    reserved, remaining = _reserve_in_place_rows(incoming, stored)
    exact, incoming, reserved = _pair_by_key(incoming, reserved, _row_key)
    pairs, incoming, _ = _pair_by_key(incoming, reserved, _position_key)
    unchanged = [old for _, old in exact]
    moved = []
    for new, old in pairs:
        if _embed_text(new) == _embed_text(old) or (
            not old.metadata and _raw_key(new) == _raw_key(old)
        ):
            moved.append(_with_stored_id(new, old))
        else:
            # Keep the original values too, or a later move could mistake a
            # stale vector for one generated from the refreshed row.
            unchanged.append(old)
    return ChunkDiff(unchanged, moved, incoming, remaining)


class ChunkCacheService:
    """Compare chunks to minimize embedding regeneration."""

    def diff_chunks(
        self,
        new_chunks: list[Chunk],
        existing_chunks: list[Chunk],
        validate_sizes: Callable[[list[Chunk]], list[Chunk]] | None = None,
    ) -> ChunkDiff:
        """Preserve in-place matches, then reuse compatible vectors for other rows."""
        in_place = _match_in_place(new_chunks, existing_chunks)
        incoming = in_place.added
        if incoming and validate_sizes is not None:
            incoming = validate_sizes(incoming)

        exact, incoming, stored = _pair_by_key(incoming, in_place.deleted, _row_key)
        formatted, incoming, stored = _pair_by_key(
            _in_file_order(incoming),
            _in_file_order(stored),
            _embed_text,
        )
        raw_candidates = [chunk for chunk in stored if not chunk.metadata]
        raw, added, remaining_raw = _pair_by_key(incoming, raw_candidates, _raw_key)
        return ChunkDiff(
            unchanged=in_place.unchanged + [old for _, old in exact],
            moved=in_place.moved
            + [_with_stored_id(new, old) for new, old in formatted + raw],
            added=added,
            deleted=[chunk for chunk in stored if chunk.metadata] + remaining_raw,
        )
