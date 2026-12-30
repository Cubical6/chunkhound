"""Find indexed PHP types whose live declaration is unambiguous."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.parsers.mappings.php_names import (
    class_name_key,
    declarations_from_source,
)
from chunkhound.utils.path_filter import path_matches_filter

# What: a type keyword and its separators. Why: declarations can span comments.
# Example: "class /* x */ " in "class /* x */ Task".
_TYPE_KEYWORD_AND_SEPARATOR = (
    r"\b(?:class|interface|trait|enum)"
    r"(?:\s|/\*(?:[^*]|\*+[^*/])*\*+/|(?://|#)[^\n]*\n)+"
)
_CANDIDATE_QUERY = """
    SELECT DISTINCT f.path FROM chunks c JOIN files f ON f.id = c.file_id
    WHERE c.chunk_type IN ('class','interface','trait','enum') AND (
        regexp_matches(c.code, ?, 'i') OR regexp_matches(c.symbol, ?, 'i')
    )
    ORDER BY f.path
"""


def _live_candidates(
    rows: list[dict[str, Any]], base_dir: Path, path_filter: str | None
) -> tuple[dict[Path, set[str]], dict[Path, str]]:
    """Read declarations once per real file and retain eligible index paths."""
    root = base_dir.resolve()
    names_by_path: dict[Path, set[str]] = {}
    eligible_paths: dict[Path, str] = {}
    for row in rows:
        indexed_path = base_dir / row["path"]
        try:
            real_path = indexed_path.resolve(strict=True)
            if not real_path.is_relative_to(root):
                continue
            relative_path = indexed_path.relative_to(base_dir).as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"Cannot locate indexed PHP candidate {indexed_path}: {exc}")
            continue

        if real_path not in names_by_path:
            if not real_path.is_file():
                logger.warning(f"Indexed PHP candidate is not a file: {indexed_path}")
                names_by_path[real_path] = set()
                continue
            try:
                source = real_path.read_bytes()
            except OSError as exc:
                logger.warning(
                    f"Cannot read indexed PHP candidate {indexed_path}: {exc}"
                )
                names_by_path[real_path] = set()
            else:
                names_by_path[real_path] = {
                    class_name_key(item.full_name)
                    for item in declarations_from_source(source)
                }
        if path_filter is None or path_matches_filter(relative_path, path_filter):
            eligible_paths.setdefault(real_path, relative_path)
    return names_by_path, eligible_paths


def find_indexed_php_imports(
    query: Callable[[str, list[Any]], list[dict[str, Any]]],
    base_dir: Path,
    missed: list[str],
    path_filter: str | None,
) -> list[str]:
    """Return unique in-scope declarations in first import order."""
    names = dict.fromkeys(map(class_name_key, missed))
    short_names = dict.fromkeys(name.rsplit("\\", 1)[-1] for name in names)
    if not short_names:
        return []
    alternatives = "|".join(map(re.escape, short_names))
    # What: a requested declaration, not a prefix. Why: PHP names allow non-ASCII
    # identifier bytes. Example: "class Task {" matches, "class Taské {" does not.
    code_pattern = (
        rf"{_TYPE_KEYWORD_AND_SEPARATOR}(?:{alternatives})"
        r"(?:[^\w\x80-\x{10ffff}]|$)"
    )
    # What: a requested type's split symbol. Why: split chunks can lose the name or
    # keyword in their text. Example: "Task_part1_part2".
    symbol_pattern = rf"^(?:{alternatives})(?:_part[0-9]+)+$"
    try:
        rows = query(_CANDIDATE_QUERY, [code_pattern, symbol_pattern])
    except Exception as exc:
        logger.warning(f"Indexed PHP import lookup failed: {exc}")
        return []

    names_by_path, eligible_paths = _live_candidates(rows, base_dir, path_filter)
    matches: dict[str, list[Path]] = {name: [] for name in names}
    for real_path, declarations in names_by_path.items():
        for name in names.keys() & declarations:
            matches[name].append(real_path)
    return [
        eligible_paths[paths[0]]
        for paths in matches.values()
        if len(paths) == 1 and paths[0] in eligible_paths
    ]
