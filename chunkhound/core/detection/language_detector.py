"""Centralized language detection for ChunkHound.

ARCHITECTURE:
- Single source of truth for all language detection
- Multi-stage strategy: content → extension → filename → fallback
- Handles content-sensitive extensions (.m for ObjC/MATLAB, Drupal for PHP)

USAGE:
    from chunkhound.core.detection import detect_language
    language = detect_language(file_path)

RATIONALE:
- Prevents scattered detection logic across services
- Makes adding new ambiguous extensions trivial
- Single point of maintenance and testing
"""

import io
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

from loguru import logger

from chunkhound.core.types.common import Language

# Content detection byte limit (performance optimization).
# Drupal PHP markers must fit in the first 1 KB.
_DRUPAL_PHP_HEADER_BYTES = 1024
DRUPAL_PHP_EXTENSIONS = frozenset(
    {".module", ".install", ".inc", ".theme", ".profile", ".engine"}
)

# What: an opening tag after an optional BOM, shebang, and whitespace.
# Only space, tab, CR, LF, or EOF may follow the tag.
# Why: account for the prefixes and check the delimiter without consuming it.
# Example: b"#!/usr/bin/env php\n<?PHP\n".
_PHP_OPENING_TAG = re.compile(
    rb"(?:\xef\xbb\xbf)?(?:#![^\n]*\n)?\s*<\?php(?=[ \t\r\n]|\Z)", re.IGNORECASE
)

# Upper bound for .m content detection. License headers are a few KB; a data
# dump on one huge line must not be loaded whole.
CONTENT_DETECTION_MAX_BYTES = 1024 * 1024

# What: an Objective-C directive at the start of a line, such as "@class Foo".
# Leading C block comments are removed first, so `/* header */ #import` counts.
# Why: a bare word match also hits MATLAB handles such as cellfun(@class, x).
_OBJC_DIRECTIVE = re.compile(
    r"""
    \s* (?: @ (?:interface|implementation|protocol|class|import) \s+ [A-Za-z_]
          | \# \s* import\b )
    """,
    re.VERBOSE,
)


def detect_language(file_path: Path) -> Language:
    """Detect programming language with content-based disambiguation.

    Strategy:
    1. Check content-sensitive extensions (Objective-C/MATLAB and Drupal PHP)
    2. Check extension mapping
    3. Check filename mapping (Makefile)
    4. Return UNKNOWN for unsupported files

    Args:
        file_path: Path to file

    Returns:
        Detected Language enum
    """
    # Stage 1: Content-based detection for ambiguous extensions
    if _is_ambiguous_extension(file_path):
        content_lang = _detect_from_content(file_path)
        if content_lang is not None:
            return content_lang

    # Stage 2: Extension-based detection (fast path)
    lang = Language.from_file_extension(file_path)
    if lang != Language.UNKNOWN:
        return lang

    # Stage 3: Return UNKNOWN for unsupported files
    return Language.UNKNOWN


def _is_ambiguous_extension(file_path: Path) -> bool:
    """Check if extension requires content-based detection.

    Add extensions here as needed:
    - .m: Objective-C vs MATLAB
    - Drupal extensions: PHP vs unknown
    - .h: (future) C vs C++ vs Objective-C headers
    - .pl: (future) Perl vs Prolog
    """
    ext = file_path.suffix.lower()
    return ext == ".m" or ext in DRUPAL_PHP_EXTENSIONS


def _detect_from_content(file_path: Path) -> Language | None:
    """Detect language by reading file content.

    Currently handles:
    - .m files: Objective-C vs MATLAB
    - Drupal extensions: PHP vs unknown

    Future: Could handle other ambiguous extensions

    Args:
        file_path: Path to file

    Returns:
        Detected language, or None if detection failed
    """
    ext = file_path.suffix.lower()

    if ext == ".m":
        return _detect_objc_vs_matlab(file_path)
    if ext in DRUPAL_PHP_EXTENSIONS:
        return _detect_drupal_php(file_path)

    return None


def _detect_drupal_php(file_path: Path) -> Language:
    """Recognize an opening tag without mistaking a truncated header for EOF."""
    try:
        with file_path.open("rb") as f:
            header = f.read(_DRUPAL_PHP_HEADER_BYTES + 1)
    except OSError:
        return Language.UNKNOWN

    match = _PHP_OPENING_TAG.match(header)
    if match is not None and match.end() <= _DRUPAL_PHP_HEADER_BYTES:
        return Language.PHP
    return Language.UNKNOWN


def _without_leading_c_comments(lines: Iterable[str]) -> Iterator[str]:
    """Yield directive candidates with leading block comments treated as whitespace."""
    in_comment = False
    for line in lines:
        start = 0
        while True:
            if in_comment:
                closing = line.find("*/", start)
                if closing == -1:
                    break
                start = closing + 2
                in_comment = False

            # Search forward rather than backtracking over possible comment ends.
            opening = line.find("/*", start)
            if opening == -1 or line[start:opening].strip():
                yield line[start:]
                break
            start = opening + 2
            in_comment = True


def _detect_objc_vs_matlab(file_path: Path) -> Language:
    """Disambiguate .m files between Objective-C and MATLAB.

    Objective-C markers, at the start of a line after any leading block comments:
    - @interface, @implementation, @protocol, @class, @import
    - #import (ObjC convention; MATLAB uses %)

    Looks for a marker in the first CONTENT_DETECTION_MAX_BYTES: a license header
    alone is often longer than 1KB.

    Default: MATLAB (more common in wild, predates ObjC .m usage)

    Args:
        file_path: Path to .m file

    Returns:
        Language.OBJC or Language.MATLAB
    """
    try:
        with open(file_path, "rb") as f:
            head = io.BytesIO(f.read(CONTENT_DETECTION_MAX_BYTES))

        # utf-8-sig drops a BOM, which would hide a marker on the first line
        lines = io.TextIOWrapper(head, encoding="utf-8-sig", errors="ignore")
        for line in _without_leading_c_comments(lines):
            if match := _OBJC_DIRECTIVE.match(line):
                logger.debug(
                    f"Detected Objective-C in {file_path.name} "
                    f"via {match.group().strip()!r}"
                )
                return Language.OBJC

        # Default to MATLAB for .m files without Objective-C markers
        # Rationale: MATLAB predates Objective-C's .m extension usage
        return Language.MATLAB

    except OSError as e:
        # If file can't be read, default to MATLAB (backward compatibility)
        logger.debug(
            f"Failed to read {file_path.name} for language detection "
            f"({e}), defaulting to MATLAB"
        )
        return Language.MATLAB
