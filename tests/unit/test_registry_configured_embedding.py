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
