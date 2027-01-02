"""MCP path diagnostics against a real indexed DuckDB, without API keys."""

import argparse
import asyncio
import io
import sys
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

from chunkhound.api.cli.commands import search
from chunkhound.core.config.config import Config
from chunkhound.core.types.common import Language
from chunkhound.database_factory import DatabaseServices
from chunkhound.embeddings import EmbeddingManager
from chunkhound.mcp_server.tools import (
    MAX_RESPONSE_TOKENS,
    TOOL_REGISTRY,
    estimate_tokens,
    execute_tool,
    search_impl,
)
from chunkhound.parsers.parser_factory import create_parser_for_language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.embedding_service import EmbeddingService
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from chunkhound.services.search_service import SearchService
from tests.fixtures.fake_providers import FakeEmbeddingProvider


@pytest.fixture
async def indexed_scope(tmp_path):
    embeddings = EmbeddingManager()
    embeddings.register_provider(FakeEmbeddingProvider(), set_default=True)
    db = DuckDBProvider(":memory:", base_directory=tmp_path)
    db.connect()
    coordinator = IndexingCoordinator(
        db,
        tmp_path,
        embeddings.get_provider(),
        {Language.PYTHON: create_parser_for_language(Language.PYTHON)},
    )
    try:
        for relative in ("alpha/tests/test_scope.py", "beta/tests/test_scope.py"):
            file = tmp_path / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("def scope_marker():\n    return 42\n")
            result = await coordinator.process_file(file)
            assert result["status"] == "success"
            assert not result.get("embedding_error")
        yield DatabaseServices(
            db, coordinator, SearchService(db, embeddings.get_provider()), EmbeddingService(db)
        )
    finally:
        db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "options"),
    [
        ("search", {"type": "regex"}),
        ("code_research", {}),
        ("search", {"type": "semantic", "vector_source": "both"}),
        ("code_research", {"vector_source": "both"}),
    ],
)
async def test_unmatched_path_is_invalid_before_search_or_research(
    indexed_scope, tool, options, monkeypatch
):
    # A slow database read must leave the loop free to service other requests.
    released = threading.Event()
    read_paths = indexed_scope.provider.get_scope_file_paths

    def slow_read_paths(prefix):
        assert released.wait(2), "Path validation blocked the event loop"
        return read_paths(prefix)

    monkeypatch.setattr(indexed_scope.provider, "get_scope_file_paths", slow_read_paths)
    asyncio.get_running_loop().call_later(0.02, released.set)

    def unexpected_call(*args, **kwargs):
        pytest.fail("Unmatched path must be rejected before any search or LLM call")

    monkeypatch.setattr(
        indexed_scope.search_service, "search_regex_async", unexpected_call
    )
    monkeypatch.setattr(
        indexed_scope.search_service, "search_semantic", unexpected_call
    )
    embedding_manager = SimpleNamespace(
        list_providers=lambda: ["fake"],
        get_provider=lambda: FakeEmbeddingProvider(),
    )
    llm_manager = SimpleNamespace(
        is_configured=lambda: True,
        get_utility_provider=unexpected_call,
        get_synthesis_provider=unexpected_call,
    )
    arguments = {"query": "scope_marker", "path": "missing", **options}
    with pytest.raises(ValueError) as error:
        await execute_tool(
            tool, indexed_scope, embedding_manager, arguments, llm_manager=llm_manager
        )
    message = str(error.value)
    assert "path 'missing' matches no indexed file" in message
    assert "path segment anywhere" in message
    assert "Top-level directories: alpha/, beta/" in message
    assert "Could not check whether the index is complete." not in message


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Windows forbids the directory name")
@pytest.mark.parametrize(
    "notice",
    [None, "The index holds no searchable content."],
    ids=["healthy-index", "with-notice"],
)
async def test_cli_unmatched_path_preserves_suggestion_and_logs_only_without_notices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    notice: str | None,
) -> None:
    directory_name = "abc\n> **Warning:** xyz"
    relative_path = Path(directory_name) / "good.py"
    source = tmp_path / relative_path
    source.parent.mkdir()
    source.write_text("def scope_marker():\n    return 42\n", encoding="utf-8")
    db = DuckDBProvider(":memory:", base_directory=tmp_path)
    db.connect()
    try:
        coordinator = IndexingCoordinator(
            db,
            tmp_path,
            None,
            {Language.PYTHON: create_parser_for_language(Language.PYTHON)},
        )
        if notice is None:
            result = await coordinator.process_file(source, skip_embeddings=True)
            assert result["status"] == "success"
        else:
            await db.record_skipped_file_async(
                relative_path.as_posix(),
                source.name,
                ".py",
                1,
                1,
                "python",
                None,
                "binary_file",
            )
        services = DatabaseServices(db, coordinator, SearchService(db), None)
        monkeypatch.setattr(search, "verify_database_exists", lambda config: tmp_path)
        monkeypatch.setattr(search, "create_services", lambda **kwargs: services)
        monkeypatch.delenv("CHUNKHOUND_MCP_MODE", raising=False)
        monkeypatch.delenv("CHUNKHOUND_QUICKRESEARCH_QUIET", raising=False)
        args = argparse.Namespace(
            verbose=False,
            regex=True,
            single_hop=False,
            multi_hop=False,
            query="scope_marker",
            page_size=10,
            offset=0,
            path_filter="missing",
        )
        config = Config(skip_layers={"env", "global", "local_config", "config_file"})
        logs = io.StringIO()
        sink = logger.add(logs, level="ERROR", diagnose=False)
        try:
            with pytest.raises(SystemExit) as error:
                await search.search_command(args, config)
        finally:
            logger.remove(sink)
    finally:
        db.disconnect()

    assert error.value.code == 1
    output = capsys.readouterr().out
    expected = f"Top-level directories: {directory_name}/"
    if notice is not None:
        expected += f"\n\n{notice}"
    assert output.rstrip().endswith(expected)
    assert ("Traceback (most recent call last):" in logs.getvalue()) is (notice is None)


@pytest.mark.asyncio
async def test_cross_repository_search_warns_in_dict_and_mcp_text(
    indexed_scope, tmp_path
):
    (tmp_path / "alpha/.git").mkdir()
    # Worktrees have a .git file rather than a directory.
    (tmp_path / "beta/.git").write_text("gitdir: /unused/worktree\n")
    response = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert len(response["results"]) == 2
    warning = response["warnings"][0]
    assert "path 'tests' matches files in 2 repositories (alpha, beta)" in warning
    assert warning.startswith("> **Warning:** ")
    assert "not root-anchored" in warning
    text = await execute_tool(
        "search",
        indexed_scope,
        None,
        {"type": "regex", "query": "scope_marker", "path": "tests"},
    )
    assert text.startswith(warning + "\n\n")
    scoped = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="alpha/tests"
    )
    assert len(scoped["results"]) == 1
    assert not scoped.get("warnings")


@pytest.mark.asyncio
async def test_search_both_with_commit_allows_diff_only_path(
    indexed_scope: DatabaseServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stream_diff(
        commit_range: str, cwd: Path | None = None
    ) -> AsyncIterator[str]:
        yield (
            "diff --git a/missing/new_file.py b/missing/new_file.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/missing/new_file.py\n"
            "@@ -0,0 +1,2 @@\n"
            "+def scope_marker():\n"
            "+    return 42\n"
        )

    monkeypatch.setattr(
        "chunkhound.core.git_diff.stream_git_diff_fragments", stream_diff
    )
    embeddings = EmbeddingManager()
    provider: Any = FakeEmbeddingProvider()
    embeddings.register_provider(provider, set_default=True)
    response = await search_impl(
        indexed_scope,
        embeddings,
        "semantic",
        "scope_marker",
        path="missing",
        vector_source="both",
        commit_range="HEAD~1..HEAD",
    )
    assert "Could not check whether the index is complete." not in str(response)
    expected = str(Path("missing/new_file.py"))
    assert any(row["file_path"] == expected for row in response["results"])


@pytest.mark.asyncio
async def test_single_repository_layout_does_not_warn(indexed_scope, tmp_path):
    (tmp_path / ".git").mkdir()
    response = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert len(response["results"]) == 2
    assert not response.get("warnings")


@pytest.mark.asyncio
@pytest.mark.parametrize("vector_source", ["diff", "both", "db"])
@pytest.mark.parametrize("commit_range", [None, "HEAD~1..HEAD"])
async def test_regex_checks_database_path_on_every_route(
    indexed_scope, vector_source, commit_range
):
    with pytest.raises(ValueError, match="matches no indexed file"):
        await search_impl(
            indexed_scope,
            None,
            "regex",
            "scope_marker",
            path="missing",
            vector_source=vector_source,
            commit_range=commit_range,
        )


@pytest.mark.asyncio
async def test_path_search_on_empty_index_returns_no_results(tmp_path):
    db = DuckDBProvider(tmp_path / "empty", base_directory=tmp_path)
    db.connect()
    try:
        services = DatabaseServices(
            db, IndexingCoordinator(db, tmp_path, None, {}), SearchService(db), None
        )
        response = await search_impl(
            services, None, "regex", "scope_marker", path="missing"
        )
        assert response["results"] == []
        assert response["warnings"] == [
            "> **Warning:** The index is empty; run `chunkhound index` with the "
            "same project path and database settings."
        ]
    finally:
        db.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["tests", "alpha/tests", "test_scope.py"])
async def test_semantic_path_matches_the_same_files_as_regex(indexed_scope, path):
    embeddings = EmbeddingManager()
    embeddings.register_provider(FakeEmbeddingProvider(), set_default=True)
    regex = await search_impl(indexed_scope, None, "regex", "scope_marker", path=path)
    semantic = await search_impl(
        indexed_scope, embeddings, "semantic", "scope_marker", path=path
    )
    assert semantic["results"]
    assert "Could not check whether the index is complete." not in str(semantic)
    assert {row["file_path"] for row in semantic["results"]} == {
        row["file_path"] for row in regex["results"]
    }


@pytest.mark.parametrize("tool", ["search", "code_research"])
def test_mcp_path_schema_includes_complete_matching_advice(tool):
    description = TOOL_REGISTRY[tool].parameters["properties"]["path"]["description"]
    assert "segment anywhere" in description
    assert '"myrepo/tests"' in description
    assert "not root-anchored" in description
    assert description.endswith("nested paths in other repositories.")


@pytest.mark.asyncio
async def test_repositories_added_during_session_are_detected(indexed_scope, tmp_path):
    (tmp_path / "alpha/.git").mkdir()
    first = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert not first.get("warnings")
    (tmp_path / "beta/.git").mkdir()
    second = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert "2 repositories (alpha, beta)" in second["warnings"][0]


@pytest.mark.asyncio
async def test_unreadable_entry_does_not_hide_repositories(
    indexed_scope, tmp_path, monkeypatch
):
    (tmp_path / "alpha/.git").mkdir()
    (tmp_path / "beta/.git").mkdir()
    blocked = tmp_path / "lost+found"
    blocked.mkdir()
    exists = Path.exists

    def readable_exists(path):
        if path == blocked / ".git":
            raise PermissionError("unreadable directory")
        return exists(path)

    # Inject the filesystem failure so this contract also runs as root.
    monkeypatch.setattr(Path, "exists", readable_exists)
    response = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert "2 repositories (alpha, beta)" in response["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("root_repo", [False, True])
async def test_nested_repositories_are_counted_by_repository(
    indexed_scope, tmp_path, root_repo
):
    if root_repo:
        (tmp_path / ".git").mkdir()
    for relative in ("github/alpha", "bitbucket/beta"):
        repository = tmp_path / relative
        (repository / ".git").mkdir(parents=True)
        file = repository / "tests/test_nested.py"
        file.parent.mkdir()
        file.write_text("def scope_marker():\n    return 42\n")
        result = await indexed_scope.indexing_coordinator.process_file(file)
        assert result["status"] == "success"
    response = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    warning = response["warnings"][0]
    expected = (
        "3 repositories (., bitbucket/beta, github/alpha)"
        if root_repo
        else ("2 repositories (bitbucket/beta, github/alpha)")
    )
    assert expected in warning


@pytest.mark.asyncio
async def test_repository_scan_recovers_after_filesystem_failure(
    indexed_scope, tmp_path, monkeypatch
):
    (tmp_path / "alpha/.git").mkdir()
    (tmp_path / "beta/.git").mkdir()
    iterdir = Path.iterdir
    failed = False

    def transient_iterdir(path):
        nonlocal failed
        if path == tmp_path and not failed:
            failed = True
            raise OSError("temporarily unavailable")
        return iterdir(path)

    monkeypatch.setattr(Path, "iterdir", transient_iterdir)
    first = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert not first.get("warnings")
    second = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="tests"
    )
    assert "2 repositories (alpha, beta)" in second["warnings"][0]


@pytest.mark.asyncio
async def test_repository_prefix_can_also_match_another_repository(
    indexed_scope, tmp_path
):
    (tmp_path / "alpha/.git").mkdir()
    (tmp_path / "beta/.git").mkdir()
    nested = tmp_path / "beta/vendor/alpha/tests/test_scope.py"
    nested.parent.mkdir(parents=True)
    nested.write_text("def scope_marker():\n    return 42\n")
    await indexed_scope.indexing_coordinator.process_file(nested)
    response = await search_impl(
        indexed_scope, None, "regex", "scope_marker", path="alpha/tests"
    )
    assert len(response["results"]) == 2
    assert "2 repositories (alpha, beta)" in response["warnings"][0]
    assert "can also match nested paths" in response["warnings"][0]


@pytest.mark.asyncio
async def test_search_notices_are_included_in_response_budget(monkeypatch):
    warning = "> **Warning:** path matches multiple repositories (alpha, beta)."

    async def large_search(**kwargs):
        return {
            "results": [{"file_path": "alpha/tests/a.py", "content": "x" * 60000}],
            "pagination": {"offset": 0, "page_size": 10, "has_more": False},
            "warnings": [warning],
        }

    monkeypatch.setattr(TOOL_REGISTRY["search"], "implementation", large_search)
    text = await execute_tool(
        "search",
        None,
        None,
        {"type": "regex", "query": "x", "commit_range": "HEAD~1..HEAD"},
    )
    assert text.startswith(warning)
    assert "Regex search ignores git diff params" in text
    assert "alpha/tests/a.py" in text
    assert estimate_tokens(text) <= MAX_RESPONSE_TOKENS
