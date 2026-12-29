"""Tests for UnifiedSearch symbol extraction robustness."""

import re
from copy import deepcopy

import pytest

from chunkhound.services.research.shared.unified_search import UnifiedSearch


def test_build_symbol_regex_supports_nonword_prefix() -> None:
    pattern = UnifiedSearch._build_symbol_regex("$request")

    assert re.search(pattern, " $request ") is not None
    assert re.search(pattern, "$request ") is not None
    assert re.search(pattern, " $requestX ") is None


def test_build_symbol_regex_keeps_word_boundary_for_identifiers() -> None:
    pattern = UnifiedSearch._build_symbol_regex("calculate_tax")
    assert pattern == r"\bcalculate_tax\b"


@pytest.mark.asyncio
async def test_extract_symbols_is_deterministic_first_seen_order() -> None:
    search = UnifiedSearch(db_services=None, embedding_manager=None)  # type: ignore[arg-type]

    chunks = [
        {"chunk_type": "comment", "symbol": "comment_line_15"},
        {
            "chunk_type": "comment",
            "symbol": "moduledoc",
            "name": "comment_name",
            "metadata": {"kind": "function"},
        },
        {"chunk_type": "function", "symbol": "comment_line_15"},
        {"chunk_type": "method", "symbol": "parse_line_7"},
        {"chunk_type": "method", "symbol": "Buffer.Write"},
        {
            "chunk_type": "section",
            "name": "Markdown heading",
            "metadata": {"kind": "section"},
        },
        {"chunk_type": "array", "symbol": "return_line_12"},
        {"symbol": "Alpha", "name": "Legacy name", "metadata": {"kind": "function"}},
        {"symbol": "Alpha"},
    ]
    original_chunks = deepcopy(chunks)

    symbols = await search.extract_symbols_from_chunks(chunks)
    assert symbols == [
        "comment_line_15",
        "parse_line_7",
        "Buffer.Write",
        "Markdown heading",
        "return_line_12",
        "Alpha",
        "Legacy name",
    ]
    assert chunks == original_chunks


@pytest.mark.asyncio
async def test_extract_symbols_handles_dict_parameters() -> None:
    search = UnifiedSearch(db_services=None, embedding_manager=None)  # type: ignore[arg-type]

    chunks = [
        {
            "chunk_type": "comment",
            "symbol": "phpdoc_line_545",
            "metadata": {
                "parameters": [{"type": "CommentType", "name": "commentParam"}]
            },
        },
        {
            "symbol": "AccessQuickLinkController",
            "metadata": {
                "parameters": [
                    {"type": "Request", "name": "$request"},
                    {"type": "Resource", "name": "$resource"},
                ]
            },
        },
    ]

    symbols = await search.extract_symbols_from_chunks(chunks)
    assert symbols == [
        "commentParam",
        "AccessQuickLinkController",
        "$request",
        "$resource",
        "CommentType",
        "Request",
        "Resource",
    ]
    assert "AccessQuickLinkController" in symbols
    assert "$request" in symbols
    assert "$resource" in symbols
    assert "Request" in symbols
    assert "Resource" in symbols
    assert symbols.index("$request") < symbols.index("Request")


@pytest.mark.asyncio
async def test_extract_symbols_handles_string_parameters() -> None:
    search = UnifiedSearch(db_services=None, embedding_manager=None)  # type: ignore[arg-type]

    chunks = [
        {
            "symbol": "complete",
            "metadata": {"parameters": ["request", "resource"]},
        }
    ]

    symbols = await search.extract_symbols_from_chunks(chunks)
    assert "complete" in symbols
    assert "request" in symbols
    assert "resource" in symbols


@pytest.mark.asyncio
async def test_extract_symbols_handles_parameters_as_string() -> None:
    search = UnifiedSearch(db_services=None, embedding_manager=None)  # type: ignore[arg-type]

    chunks = [
        {
            "symbol": "thing",
            "metadata": {"parameters": "alpha"},
        }
    ]

    symbols = await search.extract_symbols_from_chunks(chunks)
    assert "thing" in symbols
    assert "alpha" in symbols


@pytest.mark.asyncio
async def test_extract_symbols_splits_legacy_comma_string_parameters() -> None:
    search = UnifiedSearch(db_services=None, embedding_manager=None)  # type: ignore[arg-type]

    chunks = [
        {
            "symbol": "thing",
            "metadata": {"parameters": "alpha, beta"},
        }
    ]

    symbols = await search.extract_symbols_from_chunks(chunks)
    assert "alpha" in symbols
    assert "beta" in symbols
    assert "alpha, beta" not in symbols
