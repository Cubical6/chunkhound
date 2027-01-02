"""Verify embedding providers do not leak across project configurations."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.config.embedding_config import EmbeddingConfig
from chunkhound.database_factory import DatabaseServices, create_services
from chunkhound.embeddings import EmbeddingManager
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.embeddings.openai_provider import OpenAIEmbeddingProvider
from chunkhound.registry import ProviderRegistry
from chunkhound.services.directory_indexing_service import DirectoryIndexingService
from tests.contracts.mock_embed import embed_texts
from tests.contracts.pipeline_harness import (
    collect_table_counts,
    loopback_embedding_server,
)


def _respond(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
    """Return deterministic vectors in the format expected by the client."""
    texts = body["input"]
    if isinstance(texts, str):
        texts = [texts]
    payload = {
        "data": [
            {"index": index, "embedding": vector}
            for index, vector in enumerate(embed_texts(texts))
        ],
        "model": body["model"],
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }
    encoded = json.dumps(payload).encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(encoded)))
    handler.end_headers()
    handler.wfile.write(encoded)


@pytest.fixture
def embedding_server(
    clean_environment: None,
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Serve fixture embeddings without using credentials from the environment."""
    with loopback_embedding_server(_respond) as server:
        yield server


@pytest.fixture
async def caller_embedder(
    embedding_server: tuple[str, list[dict[str, Any]]],
) -> AsyncIterator[OpenAIEmbeddingProvider]:
    """Provide a caller-managed embedding client and shut it down after the test."""
    base_url, _ = embedding_server
    provider = OpenAIEmbeddingProvider(
        api_key="fixture-key", base_url=base_url, model="text-embedding-3-small"
    )
    try:
        yield provider
    finally:
        await provider.shutdown()


def _embedding_config(base_url: str) -> EmbeddingConfig:
    """Configure a client to use the loopback server."""
    return EmbeddingConfig(
        provider="openai",
        model="text-embedding-3-small",
        api_key="fixture-key",
        base_url=base_url,
    )


def _project(root: Path, embedding: EmbeddingConfig | None = None) -> Config:
    """Create an isolated project with an index under its own directory."""
    root.mkdir()
    return Config(
        target_dir=root,
        database={"path": root / ".chunkhound", "provider": "duckdb"},
        indexing={"include": ["*.py"]},
        embedding=embedding,
        skip_layers={"env", "global", "local_config", "config_file", "cli"},
    )


@asynccontextmanager
async def _open_project(
    registry: ProviderRegistry,
    config: Config,
    manager: EmbeddingManager | None = None,
) -> AsyncIterator[DatabaseServices]:
    """Compose project services and clean up resources opened for this project."""
    services = create_services(
        config.database.get_db_path(create_dirs=False),
        config,
        embedding_manager=manager,
        registry=registry,
    )
    provider = services.provider
    assert isinstance(provider, DuckDBProvider)
    with closing(provider):
        embedder = (
            registry.get_provider("embedding")
            if config.embedding is not None and manager is None
            else None
        )
        try:
            yield services
        finally:
            if embedder is not None:
                await embedder.shutdown()


async def _index(services: DatabaseServices, config: Config, source: str) -> None:
    """Write a source file and index it through the directory service."""
    root = config.target_dir
    assert root is not None
    (root / "example.py").write_text(source, encoding="utf-8")
    service = DirectoryIndexingService(services.indexing_coordinator, config)
    await service.process_directory(root)


@pytest.mark.parametrize(
    "use_empty_manager", [False, True], ids=["no-manager", "empty-manager"]
)
async def test_project_without_embedding_config_indexes_without_sending_text(
    tmp_path: Path,
    embedding_server: tuple[str, list[dict[str, Any]]],
    use_empty_manager: bool,
) -> None:
    base_url, requests = embedding_server
    registry = ProviderRegistry()
    first = _project(tmp_path / "first", _embedding_config(base_url))
    second = _project(tmp_path / "second")
    manager = EmbeddingManager() if use_empty_manager else None

    async with _open_project(registry, first) as services:
        await _index(services, first, "def first():\n    return 'first'\n")
        assert requests
        first_request_count = len(requests)

        async with _open_project(registry, second, manager) as services:
            await _index(services, second, "def second():\n    return 'second'\n")

    counts = collect_table_counts(tmp_path / "second" / ".chunkhound")
    assert len(requests) == first_request_count
    assert counts["chunks"] > 0
    assert counts["embeddings"] == 0


async def test_next_project_indexes_without_using_or_closing_manager_provider(
    tmp_path: Path,
    embedding_server: tuple[str, list[dict[str, Any]]],
    caller_embedder: OpenAIEmbeddingProvider,
) -> None:
    _, requests = embedding_server
    registry = ProviderRegistry()
    manager = EmbeddingManager()
    manager.register_provider(caller_embedder)
    first = _project(tmp_path / "first")
    second = _project(tmp_path / "second")

    async with _open_project(registry, first, manager) as services:
        await _index(services, first, "def first():\n    return 'first'\n")
        assert requests
        first_request_count = len(requests)

        with (
            patch.object(caller_embedder, "shutdown") as shutdown,
            patch.object(caller_embedder, "close", create=True) as close,
        ):
            async with _open_project(registry, second) as services:
                await _index(services, second, "def second():\n    return 'second'\n")

    shutdown.assert_not_called()
    close.assert_not_called()
    counts = collect_table_counts(tmp_path / "second" / ".chunkhound")
    assert len(requests) == first_request_count
    assert counts["chunks"] > 0
    assert counts["embeddings"] == 0


async def test_configure_existing_without_provider_drops_previous_project_provider(
    tmp_path: Path, caller_embedder: OpenAIEmbeddingProvider
) -> None:
    registry = ProviderRegistry()
    manager = EmbeddingManager()
    manager.register_provider(caller_embedder)
    first = _project(tmp_path / "first")
    second_root = tmp_path / "second"
    second = _project(second_root)

    async with _open_project(registry, first, manager):
        assert registry.get_provider("embedding") is caller_embedder
        with closing(DuckDBProvider(second.database.get_db_path(), second_root)) as db:
            registry.configure_existing(db, second)

            assert "embedding" not in registry.providers()


async def test_failed_configuration_does_not_leave_previous_project_provider(
    tmp_path: Path, embedding_server: tuple[str, list[dict[str, Any]]]
) -> None:
    base_url, _ = embedding_server
    registry = ProviderRegistry()
    first = _project(tmp_path / "first", _embedding_config(base_url))
    second = _project(
        tmp_path / "second",
        EmbeddingConfig(provider="openai", model="text-embedding-3-small"),
    )

    async with _open_project(registry, first):
        assert "embedding" in registry.providers()

        with pytest.raises(ValueError) as error:
            async with _open_project(registry, second):
                pass
        assert "Missing: api_key" in str(error.value)
        assert "embedding" not in registry.providers()

        second.embedding = None
        async with _open_project(registry, second):
            assert "embedding" not in registry.providers()


async def test_same_provider_registered_by_caller_survives_reconfiguration(
    tmp_path: Path, embedding_server: tuple[str, list[dict[str, Any]]]
) -> None:
    base_url, _ = embedding_server
    registry = ProviderRegistry()
    first = _project(tmp_path / "first", _embedding_config(base_url))
    second = _project(tmp_path / "second")

    async with _open_project(registry, first):
        embedder = registry.get_provider("embedding")
        registry.register_provider("embedding", embedder)

        async with _open_project(registry, second):
            assert registry.get_provider("embedding") is embedder


async def test_direct_embedding_registration_survives_same_manager_default(
    tmp_path: Path, caller_embedder: OpenAIEmbeddingProvider
) -> None:
    registry = ProviderRegistry()
    registry.register_provider("embedding", caller_embedder)
    manager = EmbeddingManager()
    manager.register_provider(caller_embedder, set_default=True)
    first = _project(tmp_path / "first")
    second = _project(tmp_path / "second")

    async with _open_project(registry, first, manager):
        async with _open_project(registry, second):
            assert registry.get_provider("embedding") is caller_embedder


@pytest.mark.usefixtures("clean_environment")
@pytest.mark.parametrize(
    ("missing_field", "error_message"),
    [
        ("api_key", "Missing: api_key"),
        ("database_path", "Database path not configured"),
    ],
    ids=["missing-api-key", "missing-database-path"],
)
async def test_failed_setup_drops_owned_database_and_allows_reconfiguration(
    tmp_path: Path, missing_field: str, error_message: str
) -> None:
    registry = ProviderRegistry()
    first = _project(tmp_path / "first")
    second = _project(tmp_path / "second")
    second_db_path = second.database.path
    if missing_field == "api_key":
        second.embedding = EmbeddingConfig(
            provider="openai", model="text-embedding-3-small"
        )
    else:
        second.database.path = None
    select_chunks = "SELECT code FROM chunks ORDER BY code"

    async with _open_project(registry, first) as first_services:
        await _index(first_services, first, "def first():\n    return 'first'\n")
        first_provider = first_services.provider
        first_chunks = first_provider.execute_query(select_chunks)
        assert first_chunks
        assert first_provider.is_connected

        with pytest.raises(ValueError, match=error_message):
            registry.configure(second)

        with pytest.raises(ValueError, match="No provider registered for database"):
            registry.create_indexing_coordinator()
        assert not first_provider.is_connected

        second.embedding = None
        second.database.path = second_db_path
        async with _open_project(registry, second) as second_services:
            await _index(
                second_services, second, "def second():\n    return 'second'\n"
            )
            second_chunks = second_services.provider.execute_query(select_chunks)
            assert any("return 'second'" in chunk["code"] for chunk in second_chunks)

    async with _open_project(registry, first) as reopened:
        assert reopened.provider.execute_query(select_chunks) == first_chunks


@pytest.mark.usefixtures("clean_environment")
def test_failed_setup_unregisters_but_leaves_caller_database_open(
    tmp_path: Path,
) -> None:
    registry = ProviderRegistry()
    first_root = tmp_path / "first"
    first = _project(first_root)
    second = _project(
        tmp_path / "second",
        EmbeddingConfig(provider="openai", model="text-embedding-3-small"),
    )

    with closing(DuckDBProvider(first.database.get_db_path(), first_root)) as db:
        registry.configure_existing(db, first)
        db.connect()

        with pytest.raises(ValueError, match="Missing: api_key"):
            registry.configure(second)

        with pytest.raises(ValueError, match="No provider registered for database"):
            registry.create_indexing_coordinator()
        assert db.is_connected
        assert db.execute_query("SELECT 1 AS ready") == [{"ready": 1}]


@pytest.mark.usefixtures("clean_environment")
@pytest.mark.parametrize(
    "fresh_registry", [False, True], ids=["same-registry", "fresh-registry"]
)
async def test_refused_bound_database_is_not_paired_with_new_configuration(
    tmp_path: Path, fresh_registry: bool
) -> None:
    registry = ProviderRegistry()
    first = _project(tmp_path / "first")
    second = _project(tmp_path / "second")
    select_chunks = "SELECT code FROM chunks ORDER BY code"

    async with _open_project(registry, first) as first_services:
        await _index(first_services, first, "def first():\n    return 'first'\n")
        first_provider = first_services.provider
        first_chunks = first_provider.execute_query(select_chunks)
        assert first_chunks
        target = ProviderRegistry() if fresh_registry else registry

        with pytest.raises(RuntimeError, match="service graph"):
            target.configure_existing(first_provider, second)

        assert "database" not in target.providers()
        with pytest.raises(ValueError, match="No provider registered for database"):
            target.create_indexing_coordinator()
        with pytest.raises(ValueError, match="No provider registered for database"):
            target.create_search_service()
        with pytest.raises(ValueError, match="No provider registered for database"):
            target.create_embedding_service()
        assert target.get_config() is second
        assert first_provider.is_connected
        assert first_provider.execute_query(select_chunks) == first_chunks

        async with _open_project(target, second) as second_services:
            await _index(
                second_services, second, "def second():\n    return 'second'\n"
            )
            second_chunks = second_services.provider.execute_query(select_chunks)
            assert any("return 'second'" in chunk["code"] for chunk in second_chunks)
            assert first_provider.execute_query(select_chunks) == first_chunks


@pytest.mark.usefixtures("clean_environment")
def test_failed_configure_existing_keeps_no_database_and_allows_retry(
    tmp_path: Path,
) -> None:
    registry = ProviderRegistry()
    second_root = tmp_path / "second"
    second = _project(second_root)
    manager = EmbeddingManager()
    failure = RuntimeError("embedding manager failed")

    with closing(DuckDBProvider(second.database.get_db_path(), second_root)) as db:
        db.connect()
        with patch.object(manager, "get_default_provider", side_effect=failure):
            with pytest.raises(RuntimeError, match="embedding manager failed") as error:
                registry.configure_existing(db, second, manager)

        assert error.value is failure
        assert "database" not in registry.providers()
        assert db.is_connected

        registry.configure_existing(db, second)

        assert registry.get_provider("database") is db
        assert db.execute_query("SELECT 1 AS ready") == [{"ready": 1}]
