"""Keep research evidence consistent with the indexed revision and report drift."""

import re
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

import xxhash
from loguru import logger

from chunkhound.core.utils.chunk_utils import get_chunk_id

EXCERPT_SEPARATOR = "\n\n...\n\n"
_MAX_NAMES = 20

type _SourceState = Literal["changed", "unreadable"]
type _SourceChanges = dict[tuple[_SourceState, bool], set[str]]
current_changed_sources: ContextVar[_SourceChanges | None] = ContextVar(
    "chunkhound_research_changed_sources", default=None
)


def _record_source_state(
    state: _SourceState, file_path: str, *, diff_mode: bool
) -> None:
    """Share source drift with the research run that requested the read."""
    sources = current_changed_sources.get()
    if sources is not None:
        sources.setdefault((state, diff_mode), set()).add(file_path)


def _read_live_source(
    base_directory: Callable[[], Path],
    file_path: str,
    chunks: list[dict[str, Any]],
    *,
    diff_mode: bool,
) -> tuple[str | None, bool]:
    """Check the exact bytes that supply working-tree text against the hits."""
    path = Path(file_path)
    if not path.is_absolute():
        path = base_directory() / path
    try:
        data = path.read_bytes() if path.is_file() else None
    except OSError as exc:
        logger.warning(f"Unable to read source file {file_path}: {exc}")
        data = None
    if data is None:
        _record_source_state("unreadable", file_path, diff_mode=diff_mode)
        return None, False

    known_hashes = {
        chunk["content_hash"] for chunk in chunks if chunk.get("content_hash")
    }
    changed = bool(known_hashes) and known_hashes != {xxhash.xxh3_64(data).hexdigest()}
    if changed:
        _record_source_state("changed", file_path, diff_mode=diff_mode)
    text = data.decode("utf-8", "ignore").replace("\r\n", "\n").replace("\r", "\n")
    return text, changed


def read_indexed_source(
    base_directory: Callable[[], Path], file_path: str, chunks: list[dict[str, Any]]
) -> tuple[str | None, bool]:
    """Use stored excerpts when the indexed source is no longer available on disk."""
    live, changed = _read_live_source(
        base_directory, file_path, chunks, diff_mode=False
    )
    if live is not None and not changed:
        return live, False

    excerpts: list[str] = []
    seen: set[int | str] = set()
    for chunk in sorted(chunks, key=lambda match: match.get("start_line") or 0):
        text = chunk.get("content") or chunk.get("code")
        chunk_id = get_chunk_id(chunk)
        if not text or chunk_id in seen:
            continue
        excerpts.append(text)
        if chunk_id is not None:
            seen.add(chunk_id)
    indexed = EXCERPT_SEPARATOR.join(excerpts) if excerpts else None
    return indexed, True


def read_diff_current_source(
    base_directory: Callable[[], Path], file_path: str, chunks: list[dict[str, Any]]
) -> str | None:
    """Report drift without replacing working-tree context for a historical diff."""
    live, _ = _read_live_source(base_directory, file_path, chunks, diff_mode=True)
    return live


def _path_code_span(path: str) -> str:
    """Render a literal path even when it contains Markdown delimiters."""
    backticks = re.findall(r"`+", path)
    if backticks:
        fence = "`" * (max(map(len, backticks)) + 1)
        return f"{fence} {path} {fence}"
    return f"`{path}`"


def _format_names(paths: set[str]) -> str:
    """List affected paths in stable order without overwhelming the answer."""
    names = ", ".join(_path_code_span(path) for path in sorted(paths)[:_MAX_NAMES])
    if len(paths) > _MAX_NAMES:
        names += f" and {len(paths) - _MAX_NAMES} more"
    return names


def apply_changed_sources_note(result: dict[str, Any]) -> dict[str, Any]:
    """Tell callers which evidence no longer matches the working tree."""
    sources = current_changed_sources.get()
    if not sources:
        return result

    warnings = []
    for (state, diff_mode), paths in sorted(sources.items()):
        names = _format_names(paths)
        if state == "changed":
            detail = (
                "The answer may use current text where a matching excerpt is "
                "available; line numbers from the index may be off."
                if diff_mode
                else "The answer and its line numbers use indexed text for these files."
            )
            warnings.append(f"Files changed since indexing: {names}. {detail}")
        else:
            detail = (
                "Current text is not available."
                if diff_mode
                else "Where available, the answer and its line numbers "
                "use indexed text."
            )
            warnings.append(f"Files no longer readable on disk: {names}. {detail}")

    metadata = result.setdefault("metadata", {})
    metadata.setdefault("warnings", []).extend(warnings)
    notes = "\n\n".join(f"> **Note:** {warning}" for warning in warnings)
    result["answer"] = f"{notes}\n\n{result.get('answer', '')}"
    return result
