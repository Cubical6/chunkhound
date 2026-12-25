"""Search errors and empty pages through DuckDB, CLI, and MCP."""

import argparse
import asyncio
import json
from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from chunkhound.api.cli.commands.search import search_command
from chunkhound.api.cli.parsers.search_parser import add_search_subparser
from chunkhound.core.config.config import Config
from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.core.models import Chunk, File
from chunkhound.core.types import (
    ChunkType,
    FileId,
    FilePath,
    Language,
    LineNumber,
    Timestamp,
)
from chunkhound.database_factory import DatabaseServices, create_services
from chunkhound.interfaces.database_provider import DatabaseProvider
from chunkhound.mcp_server.common import handle_tool_call
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.registry import get_provider

_CODE = "def Foo():\n    return 1"
_VECTOR = [1.0, 0.0, 0.0]


@pytest.fixture
def search_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """Isolate the search index and registry from other tests and user settings."""
    monkeypatch.setattr("chunkhound.registry._registry", None)
    return Config(
        skip_layers={"env", "global", "local_config", "config_file"},
        database=DatabaseConfig(path=tmp_path / "search.duckdb"),
        target_dir=tmp_path,
        embeddings_disabled=True,
    )


@pytest.fixture
def services(search_config: Config) -> Iterator[DatabaseServices]:
    """Open a temporary index with real search services and no external providers."""
    services = create_services(search_config.database.get_db_path(), search_config)
    try:
        yield services
    finally:
        services.provider.disconnect()


def _store_chunks(db: DatabaseProvider, count: int = 1) -> list[int]:
    """Populate an empty index with searchable chunks from one file."""
    file_id = db.insert_file(
        File(
            path=FilePath("src/example.py"),
            mtime=Timestamp(0.0),
            size_bytes=(len(_CODE) + 1) * count,
            language=Language.PYTHON,
        )
    )
    return db.insert_chunks_batch(
        [
            Chunk(
                symbol="Foo",
                start_line=LineNumber(2 * index + 1),
                end_line=LineNumber(2 * index + 2),
                code=_CODE,
                chunk_type=ChunkType.FUNCTION,
                file_id=FileId(file_id),
                language=Language.PYTHON,
            )
            for index in range(count)
        ]
    )


@pytest.mark.parametrize("has_chunk", [False, True], ids=["empty", "with-chunk"])
@pytest.mark.parametrize(
    "pattern",
    [
        "foo(",
        "(?<!x)foo",
        r"foo(?=\()",
        r"(a)\1",
        "[z-a]",
        "*a",
        "a{2000}",
        "foo\\",
        "[[:foo:]]",
    ],
)
def test_invalid_regex_raises_on_empty_and_populated_indexes(
    services: DatabaseServices, has_chunk: bool, pattern: str
) -> None:
    db = services.provider
    if has_chunk:
        _store_chunks(db)

    with pytest.raises(ValueError, match="Invalid regex pattern") as caught:
        db.search_regex(pattern)

    assert repr(pattern) in str(caught.value)
    assert "RE2" in str(caught.value)
    assert "without lookaround or backreferences" in str(caught.value)
    assert isinstance(caught.value.__cause__, duckdb.InvalidInputException)


@pytest.mark.parametrize("pattern", ["(?i)foo", ""])
def test_valid_regex_with_hit(services: DatabaseServices, pattern: str) -> None:
    db = services.provider
    (chunk_id,) = _store_chunks(db)

    results, page = db.search_regex(pattern)

    assert [hit["chunk_id"] for hit in results] == [chunk_id]
    assert page["total"] == 1


def test_valid_regex_without_hits_returns_empty_page(
    services: DatabaseServices,
) -> None:
    db = services.provider
    _store_chunks(db)

    assert db.search_regex("absent", page_size=5, offset=2) == (
        [],
        {
            "offset": 2,
            "page_size": 5,
            "has_more": False,
            "next_offset": None,
            "total": 0,
        },
    )


def test_regex_reports_invalid_path_as_path_error(services: DatabaseServices) -> None:
    with pytest.raises(
        ValueError, match=r"Path filter contains forbidden pattern: \.\."
    ):
        services.provider.search_regex("Foo", path_filter="../src")


def test_regex_database_error_propagates(services: DatabaseServices) -> None:
    db = services.provider
    db.execute_query("DROP TABLE chunks")

    with pytest.raises(duckdb.CatalogException, match="chunks"):
        db.search_regex("Foo")


def _store_embedded_chunks(db: DatabaseProvider, count: int = 1) -> list[int]:
    """Populate an empty index with vectors searchable without a model call."""
    chunk_ids = _store_chunks(db, count)
    db.insert_embeddings_batch(
        [
            {
                "chunk_id": chunk_id,
                "provider": "test",
                "model": "mini",
                "embedding": _VECTOR,
                "dims": len(_VECTOR),
            }
            for chunk_id in chunk_ids
        ]
    )
    return chunk_ids


@pytest.fixture
def embedded_chunk(services: DatabaseServices) -> int:
    """Store one chunk with a queryable vector."""
    (chunk_id,) = _store_embedded_chunks(services.provider)
    return chunk_id


def test_semantic_database_error_propagates(
    services: DatabaseServices, embedded_chunk: int
) -> None:
    db = services.provider
    matches, _ = db.search_semantic(_VECTOR, "test", "mini")
    assert [hit["chunk_id"] for hit in matches] == [embedded_chunk]
    db.execute_query("DROP TABLE chunks")

    with pytest.raises(duckdb.CatalogException, match="chunks"):
        db.search_semantic(_VECTOR, "test", "mini")


def test_valid_semantic_without_hits_returns_empty_page(
    services: DatabaseServices, embedded_chunk: int
) -> None:
    db = services.provider
    results, page = db.search_semantic(_VECTOR, "test", "other-model")

    assert results == []
    assert page["total"] == 0


def test_semantic_missing_embeddings_table_returns_empty_page(
    services: DatabaseServices,
) -> None:
    db = services.provider
    _store_chunks(db)

    assert db.search_semantic(_VECTOR, "test", "mini", page_size=5, offset=2) == (
        [],
        {"offset": 2, "page_size": 5, "has_more": False, "total": 0},
    )


def test_read_only_semantic_search_without_hnsw_index(
    search_config: Config, tmp_path: Path
) -> None:
    db_path = search_config.database.get_db_path()
    writer = DuckDBProvider(db_path, base_directory=tmp_path)
    writer.connect()
    try:
        # Enough vectors to trigger crash recovery if the search tries to rebuild.
        chunk_ids = _store_embedded_chunks(writer, count=32)
        writer.ensure_all_hnsw_indexes()
        writer.execute_query(f"DROP INDEX idx_hnsw_{len(_VECTOR)}")
    finally:
        writer.disconnect()

    reader = DuckDBProvider(
        db_path, base_directory=tmp_path, config=DatabaseConfig(read_only=True)
    )
    reader.connect()
    try:
        assert reader.get_existing_vector_indexes() == []
        assert (
            reader.execute_query(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name = 'chunkhound_hnsw_rebuild'"
            )
            == []
        )

        hits, page = reader.search_semantic(
            _VECTOR, "test", "mini", page_size=len(chunk_ids)
        )
        assert {hit["chunk_id"] for hit in hits} == set(chunk_ids)
        assert page["total"] == len(chunk_ids)

        hits, page = reader.search_semantic(_VECTOR, "test", "other-model")
        assert hits == []
        assert page == {
            "offset": 0,
            "page_size": 10,
            "has_more": False,
            "next_offset": None,
            "total": 0,
        }
    finally:
        reader.disconnect()


@pytest.mark.asyncio
async def test_cli_invalid_regex_reports_error_and_exits_one(
    search_config: Config,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CHUNKHOUND_MCP_MODE", raising=False)
    db = DuckDBProvider(search_config.database.get_db_path(), tmp_path)
    db.connect()
    db.disconnect()
    parser = argparse.ArgumentParser()
    add_search_subparser(parser.add_subparsers())
    args = parser.parse_args(["search", "--regex", "foo("])

    try:
        with pytest.raises(SystemExit) as caught:
            await search_command(args, search_config)
    finally:
        get_provider("database").disconnect()

    assert caught.value.code == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "Search failed: Invalid regex pattern" in output
    assert "No results found" not in output


@pytest.mark.asyncio
async def test_mcp_invalid_regex_returns_error_content(
    services: DatabaseServices,
) -> None:
    ready = asyncio.Event()
    ready.set()

    (content,) = await handle_tool_call(
        tool_name="search",
        arguments={"type": "regex", "query": "foo("},
        services=services,
        embedding_manager=None,
        initialization_complete=ready,
    )

    assert content.type == "text"
    error = json.loads(content.text)["error"]
    assert error["type"] == "ValueError"
    assert "Invalid regex pattern 'foo('" in error["message"]
