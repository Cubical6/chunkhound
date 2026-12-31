"""Find indexed PHP types whose live declaration is unambiguous."""

import errno
import json
import re
import stat
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.parsers.mappings.php_names import (
    class_name_key,
    declarations_from_source,
    namespaces_from_source,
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
    WHERE f.language = 'php' AND c.chunk_type IN ('class','interface','trait','enum')
    AND (
        regexp_matches(c.code, ?, 'i') OR regexp_matches(c.symbol, ?, 'i')
    )
    ORDER BY f.path
"""
_UNREADABLE_QUERY = """
    SELECT f.path, c.chunk_type, c.symbol, c.code, c.metadata, c.start_line
    FROM chunks c JOIN files f ON f.id = c.file_id
    WHERE f.path IN (SELECT unnest(?::VARCHAR[])) AND f.language = 'php'
      AND c.chunk_type IN ('import','class','interface','trait','enum')
    ORDER BY f.path, c.start_line, c.start_byte, c.id
"""


def _unsplit_symbol(symbol: str, declared_names: Collection[str] = ()) -> str:
    """Remove split markers without stripping a suffix from a declared name."""
    while class_name_key(symbol) not in declared_names:
        stem, separator, number = symbol.rpartition("_part")
        if not separator or not number.isascii() or not number.isdecimal():
            break
        symbol = stem
    return symbol


def _is_absent(exc: OSError) -> bool:
    """Distinguish a path that cannot name a regular file from an unknown one."""
    return (
        isinstance(exc, (FileNotFoundError, NotADirectoryError, IsADirectoryError))
        or exc.errno == errno.ELOOP
        or getattr(exc, "winerror", None) == 1921
    )


def _is_regular_file(path: Path) -> bool:
    """Check whether a path names a regular file without hiding access errors."""
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        if _is_absent(exc):
            return False
        raise
    return stat.S_ISREG(mode)


def _read_live_names(real_path: Path, indexed_path: Path) -> set[str] | None:
    """Read proven declarations, or report that the file could not be checked."""
    try:
        source = real_path.read_bytes() if _is_regular_file(real_path) else None
    except OSError as exc:
        logger.warning(f"Cannot read indexed PHP candidate {indexed_path}: {exc}")
        return set() if _is_absent(exc) else None
    if source is None:
        logger.warning(f"Indexed PHP candidate is not a file: {indexed_path}")
        return set()
    return {class_name_key(item.full_name) for item in declarations_from_source(source)}


def _may_be_in_project(path: Path, root: Path) -> bool:
    """Exclude an inaccessible path only if its location is known to be outside."""
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return True
    return resolved.is_relative_to(root)


def _live_candidates(
    rows: list[dict[str, Any]], base_dir: Path, path_filter: str | None
) -> tuple[dict[Path, set[str] | None], dict[Path, str], list[str]]:
    """Read each real file once and retain index paths for unresolved reads."""
    root = base_dir.resolve()
    names_by_path: dict[Path, set[str] | None] = {}
    eligible_paths: dict[Path, str] = {}
    unreadable_paths: list[str] = []
    for row in rows:
        indexed_path = base_dir / row["path"]
        try:
            real_path = indexed_path.resolve(strict=True)
            if not real_path.is_relative_to(root):
                continue
            relative_path = indexed_path.relative_to(base_dir).as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning(f"Cannot locate indexed PHP candidate {indexed_path}: {exc}")
            if (
                isinstance(exc, OSError)
                and not _is_absent(exc)
                and _may_be_in_project(indexed_path, root)
            ):
                unreadable_paths.append(row["path"])
            continue

        if real_path not in names_by_path:
            names_by_path[real_path] = _read_live_names(real_path, indexed_path)
        if names_by_path[real_path] is None:
            unreadable_paths.append(row["path"])
            continue
        if path_filter is None or path_matches_filter(relative_path, path_filter):
            eligible_paths.setdefault(real_path, relative_path)
    return names_by_path, eligible_paths, unreadable_paths


def _indexed_namespaces(row: dict[str, Any]) -> set[str]:
    """Recover namespaces whose headers were shortened or split at indexing."""
    source = f"<?php {row['code']}".encode()
    headers = namespaces_from_source(source)
    if headers:
        return headers
    # The stored header of a braced namespace stops before its opening brace.
    # Do not complete a split header this way: it could name only a prefix.
    symbol = row["symbol"] or ""
    if _unsplit_symbol(symbol) == symbol:
        headers = namespaces_from_source(source + b"\n{}")
        if headers:
            return headers
    try:
        metadata = json.loads(row["metadata"] or "{}")
    except json.JSONDecodeError:
        return set()
    if isinstance(metadata, dict):
        namespace = metadata.get("namespace")
        if isinstance(namespace, str):
            header = f"<?php namespace {namespace}\n{{}}".encode()
            return namespaces_from_source(header)
    return set()


def _indexed_short_names(rows: list[dict[str, Any]]) -> set[str]:
    """Recover declared type names from fragments in source order.

    Parsing fragments separately loses the context of split comments and strings.
    Symbols cover declarations that cannot be recovered from the combined text.
    """
    code = "\n".join(row["code"] for row in rows)
    declared_names = {
        class_name_key(item.full_name.rsplit("\\", 1)[-1])
        for item in declarations_from_source(f"<?php {code}".encode())
    }
    symbol_names = {
        class_name_key(_unsplit_symbol(row["symbol"], declared_names))
        for row in rows
        if row["symbol"]
    }
    return declared_names | symbol_names


def _blocked_names(rows: list[dict[str, Any]], names: Iterable[str]) -> set[str]:
    """Find requested names possibly declared by each unreadable file."""
    namespaces_by_path: dict[str, set[str]] = defaultdict(set)
    type_rows_by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        path = row["path"]
        if row["chunk_type"] == "import":
            namespaces = _indexed_namespaces(row)
            namespaces_by_path[path].update(map(class_name_key, namespaces))
        else:
            type_rows_by_path[path].append(row)

    short_names_by_path = {
        path: _indexed_short_names(type_rows)
        for path, type_rows in type_rows_by_path.items()
    }
    blocked: set[str] = set()
    for name in names:
        namespace, _, short_name = name.rpartition("\\")
        if any(
            short_name in short_names
            and namespace in (namespaces_by_path[path] or {""})
            for path, short_names in short_names_by_path.items()
        ):
            blocked.add(name)
    return blocked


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

    names_by_path, eligible_paths, unreadable_paths = _live_candidates(
        rows, base_dir, path_filter
    )
    blocked: set[str] = set()
    if unreadable_paths:
        try:
            unreadable_rows = query(_UNREADABLE_QUERY, [unreadable_paths])
        except Exception as exc:
            logger.warning(f"Indexed PHP import lookup failed: {exc}")
            return []
        blocked = _blocked_names(unreadable_rows, names)

    matches: dict[str, list[Path]] = {name: [] for name in names if name not in blocked}
    for real_path, declarations in names_by_path.items():
        if not declarations:
            continue
        for name in matches.keys() & declarations:
            matches[name].append(real_path)
    return [
        eligible_paths[paths[0]]
        for paths in matches.values()
        if len(paths) == 1 and paths[0] in eligible_paths
    ]
