"""Exercise index gap notices through MCP responses and the CLI commands."""

import argparse
import asyncio
import errno
import json
import os
import stat
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from duckdb import BinderException
from loguru import logger

from chunkhound import pipeline_bridge
from chunkhound.api.cli.commands.research import research_command
from chunkhound.api.cli.commands.search import search_command
from chunkhound.core.config.config import Config
from chunkhound.core.config.embedding_factory import EmbeddingProviderFactory
from chunkhound.database_factory import DatabaseServices
from chunkhound.embeddings import EmbeddingManager
from chunkhound.interfaces.embedding_provider import RerankResult
from chunkhound.interfaces.llm_provider import LLMResponse, OutputLimitIntent
from chunkhound.llm_manager import LLMManager
from chunkhound.mcp_server.base import MCPServerBase
from chunkhound.mcp_server.common import handle_tool_call
from chunkhound.mcp_server.http_server import HttpMCPServer
from chunkhound.mcp_server.tools import MAX_RESPONSE_TOKENS, estimate_tokens
from chunkhound.providers.database.duckdb.schema_constants import (
    _create_embedding_table_sql,
)
from chunkhound.providers.database.duckdb_provider import (
    DuckDBProvider,
    DuckDBTransactionConflictError,
)
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseRustPipelineInProgressError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services import rust_pipeline_runner
from chunkhound.services.directory_indexing_service import DirectoryIndexingError
from chunkhound.services.index_gaps import (
    IndexGapSnapshot,
    IndexGapState,
    index_gap_warnings,
)
from chunkhound.services.realtime.service import RealtimeIndexingService
from chunkhound.utils import file_patterns
from chunkhound.utils.hashing import compute_file_hash
from tests.fixtures.fake_providers import ConstantEmbeddingProvider, FakeLLMProvider

WARNING = "> **Warning:** "
PARSE = "1 file is missing from the index after a parse failure"
INCOMPLETE = "1 file has incomplete index data"
LIVE = "1 file failed to update live and may be missing or outdated"
SCAN = "The last directory scan failed; check `daemon_status` for details."
BUILDING = "The index is still being built; check `daemon_status` and retry."
EMPTY_CLI = (
    "The index is empty; run `chunkhound index` with the same project path "
    "and database settings."
)
EMPTY_SERVER = "The index is empty; check `daemon_status` and retry."
EMPTY_READ_ONLY = (
    "The index is empty and database.read_only (--read-only) prevents indexing; "
    "stop the MCP server, turn read-only off and run `chunkhound index` "
    "with the same project path and database settings."
)
EMPTY_REALTIME_DISABLED = (
    "The index is empty and mcp.realtime_indexing=false prevents indexing; "
    "stop the MCP server and run `chunkhound index` with the same project path "
    "and database settings."
)
NO_CONTENT = "The index holds no searchable content."
NO_RESULTS = "No results found."
MISSING_QUERY = "no_such_symbol"
DISCOVERY = "File discovery was incomplete."
CHECK = "Could not check whether the index is complete."
EMBEDDING_GAP = "no embedding that semantic search can use"
MISSING_BAD_VECTOR = (
    f"{WARNING}1 chunk in 1 file has {EMBEDDING_GAP}, "
    "so it cannot find it; regex search can: `bad.py`."
)
FIRST = "The first scan of this index has not finished"
FIRST_NOTICE = f"{FIRST}, so results may be incomplete."
SOURCE = "def alpha_marker():\n    return 'a searchable value'\n"
JSON_SOURCE = '{"alpha_marker": "a searchable value"}\n'
LARGE_CONFIG = json.dumps({"alpha_marker": "x" * 2048})
ANSWER = "The alpha function returns a searchable value to its caller."
EMPTY_RESEARCH_ANSWER = (
    "No relevant code context found for: 'What does alpha do?'.\n\n"
    "Try a more code-specific question. Helpful patterns:\n"
    "- Name files or modules (e.g., 'services/deep_research_service.py')\n"
    "- Mention classes/functions (e.g., 'DeepResearchService._single_pass_synthesis')\n"
    "- Include keywords that appear in code (constants, config keys)\n"
)
TIMEOUT = f"{pipeline_bridge.PARSE_TIMEOUT_ERROR_PREFIX} 1s"


class _ResearchModel(FakeLLMProvider):
    """Answer from the real research pipeline without contacting a model."""

    on_completion: Callable[[], Awaitable[None]] | None = None
    answer = (ANSWER + " ") * 24

    async def complete(
        self,
        prompt: str,
        system: str | None = None,
        max_completion_tokens: int | OutputLimitIntent = 4096,
        timeout: int | None = None,
    ) -> LLMResponse:
        """Allow a test to coordinate an index change with synthesis."""
        if "Extract atomic facts from this source material:" in prompt:
            content = "[]"
        else:
            if self.on_completion is not None:
                callback, self.on_completion = self.on_completion, None
                await callback()
            content = self.answer
        return LLMResponse(
            content=content, tokens_used=100, model=self.model, finish_reason="stop"
        )

    async def complete_structured(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Keep exploration on the evidence returned by the real search."""
        return {"questions": [], "gaps": []}


class _Embeddings(ConstantEmbeddingProvider):
    """Coordinate an update while the real semantic query awaits its embedding."""

    on_query: Callable[[], Awaitable[None]] | None = None

    @property
    def base_url(self) -> str:
        """Identify the offline endpoint for token estimation."""
        return "https://embeddings.invalid"

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Run the scheduled update once at the provider boundary."""
        if texts == ["alpha_marker"] and self.on_query is not None:
            callback, self.on_query = self.on_query, None
            await callback()
        return await super().embed(texts)

    async def rerank(
        self, query: str, documents: list[str], top_k: int | None = None
    ) -> list[RerankResult]:
        """Keep the deliberately tiny corpus above the research relevance cutoff."""
        count = len(documents) if top_k is None else min(top_k, len(documents))
        return [RerankResult(index=index, score=1.0) for index in range(count)]


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """Configure an isolated on-disk database and offline model providers."""
    monkeypatch.setattr("chunkhound.registry._registry", None)
    monkeypatch.delenv("CHUNKHOUND_QUICKRESEARCH_QUIET", raising=False)
    root = tmp_path.resolve() / "project"
    root.mkdir()
    model = _ResearchModel()
    embeddings = _Embeddings(dims=16)
    monkeypatch.setattr(LLMManager, "_create_provider", lambda *_: model)
    monkeypatch.setattr(EmbeddingProviderFactory, "create_provider", lambda *_: embeddings)
    run_pipeline = rust_pipeline_runner.run_rust_pipeline

    async def scan_without_native_embeddings(
        files: list[tuple[Path, str | None]], **options: Any
    ) -> dict[str, Any]:
        """Keep the real scan offline while leaving Python embeddings available."""
        options["skip_embeddings"] = True
        return await run_pipeline(files, **options)

    monkeypatch.setattr(
        rust_pipeline_runner, "run_rust_pipeline", scan_without_native_embeddings
    )
    return Config(
        target_dir=root,
        database={"path": root / ".chunkhound", "provider": "duckdb"},
        indexing={
            "realtime_backend": "polling",
            "discovery_backend": "python",
            "include": ["*.py", "*.json", "*.bin"],
            "config_file_size_threshold_kb": 1,
        },
        mcp={"realtime_indexing": False},
        embedding={"provider": "openai", "api_key": "offline", "output_dims": 16},
        llm={"provider": "openai", "api_key": "offline"},
        research={"algorithm": "v3", "query_expansion_enabled": False},
        skip_layers={"env", "global", "local_config", "config_file"},
    )


def _root(config: Config) -> Path:
    assert config.target_dir is not None
    return config.target_dir


@asynccontextmanager
async def _server(
    config: Config, *, wait_for_deferred_start: bool = True
) -> AsyncIterator[HttpMCPServer]:
    """Start the real server lifecycle without opening a listening socket."""
    server = HttpMCPServer(config, args=argparse.Namespace(path=_root(config)))
    try:
        await server.initialize()
        server._initialization_complete.set()
        if wait_for_deferred_start:
            assert server._deferred_start_task is not None
            await asyncio.wait_for(server._deferred_start_task, timeout=15)
        yield server
    finally:
        await server.cleanup()


def _services(server: MCPServerBase) -> DatabaseServices:
    assert server.services is not None
    return server.services


def _db(server: MCPServerBase) -> DuckDBProvider:
    provider = _services(server).provider
    assert isinstance(provider, DuckDBProvider)
    return provider


def _worker(server: HttpMCPServer) -> RealtimeIndexingService:
    return RealtimeIndexingService(_services(server), server.config)


async def _call(server: MCPServerBase, tool: str, **arguments: Any) -> str:
    """Return the serialized text a caller receives from the MCP handler."""
    content = await handle_tool_call(
        tool_name=tool,
        arguments=arguments,
        services=server.services,
        embedding_manager=server.embedding_manager,
        initialization_complete=server._initialization_complete,
        scan_progress=server._scan_progress_for_tool(tool),
        llm_manager=server.llm_manager,
        config=server.config,
        ensure_services=server.ensure_tool_services,
    )
    return content[0].text


async def _search(
    server: MCPServerBase,
    kind: str = "regex",
    *,
    query: str = "alpha_marker",
    **options: Any,
) -> str:
    """Search the corpus through the MCP tool handler."""
    return await _call(server, "search", query=query, type=kind, **options)


async def _research(server: HttpMCPServer, **options: Any) -> str:
    return await _call(server, "code_research", query="What does alpha do?", **options)


async def _scan(server: HttpMCPServer) -> None:
    """Run a directory scan through the same entry point as MCP startup."""
    await server._run_directory_scan(_root(server.config), "test", no_embeddings=True)


async def _seed(
    server: HttpMCPServer, name: str = "good.py", *, skip_embeddings: bool = False
) -> Path:
    """Store a real searchable file, with vectors unless generation is deferred."""
    content = JSON_SOURCE if name.endswith(".json") else SOURCE
    file = _source(server.config, name, content)
    result = await _services(server).indexing_coordinator.process_file(
        file, skip_embeddings=skip_embeddings
    )
    assert result["status"] == "success", result
    assert not result.get("embedding_error"), result
    return file


def _source(config: Config, name: str, content: str = SOURCE) -> Path:
    """Write a source file without updating the index."""
    file = _root(config) / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content, encoding="utf-8")
    return file


async def _live(worker: RealtimeIndexingService, file: Path) -> None:
    await worker._process_change_mutation(worker._build_mutation("change", file))


async def _generate_missing_vectors(server: HttpMCPServer) -> None:
    """Finish embedding work deferred by ingestion."""
    result = await _services(server).indexing_coordinator.generate_missing_embeddings()
    assert result["status"] in {"success", "complete"}, result


def _live_parse_failure(
    patch: pytest.MonkeyPatch, file: Path, error: str = "parser could not read source"
) -> None:
    """Fail a single file at the live parser boundary."""
    parse = pipeline_bridge._parse_one_file

    def parse_one(args):
        return ("", [], error, None) if Path(args[0]) == file else parse(args)

    patch.setattr(pipeline_bridge, "_parse_one_file", parse_one)


def _scan_parse_failure(patch: pytest.MonkeyPatch, file: Path) -> None:
    """Report a timeout to the native writer while parsing all other files normally."""
    parse = pipeline_bridge.parse_batch_callback

    def parse_batch(paths, config, **kwargs):
        others = [path for path in paths if Path(path) != file]
        results = iter(parse(others, config, **kwargs) if others else [])
        return [("", [], TIMEOUT, None) if Path(path) == file else next(results) for path in paths]

    patch.setattr(pipeline_bridge, "parse_batch_callback", parse_batch)


async def _skip_row(db: DuckDBProvider, name: str, reason: str) -> None:
    """Store the chosen diagnostic with no chunks through the provider."""
    await db.record_skipped_file_async(name, Path(name).name, ".py", 1, 1, "python", None, reason)


@contextmanager
def _close_cli_databases() -> Iterator[None]:
    """Close every provider the command opens, including replaced ones."""
    open_provider = DuckDBProvider._open
    tracked: set[DuckDBProvider] = set()
    with ExitStack() as cleanup, pytest.MonkeyPatch.context() as patch:
        def track_open(provider: DuckDBProvider) -> None:
            """Register cleanup before opening in case setup fails partway."""
            if provider not in tracked:
                tracked.add(provider)
                cleanup.callback(provider.close)
            open_provider(provider)

        patch.setattr(DuckDBProvider, "_open", track_open)
        yield


async def _cli_search(
    config: Config,
    *,
    regex: bool,
    single_hop: bool = False,
    query: str = "alpha_marker",
    last_n_commits: int | None = None,
    path: str | None = None,
) -> None:
    """Run the CLI command against the closed server's persisted index."""
    with _close_cli_databases():
        await search_command(
            argparse.Namespace(
                verbose=False, regex=regex, single_hop=single_hop, multi_hop=False,
                query=query, page_size=10, offset=0, path_filter=path,
                last_n_commits=last_n_commits,
            ),
            config,
        )


async def _cli_research(config: Config, *, path: str | None = None) -> None:
    """Run research against the persisted index and release its connections."""
    with _close_cli_databases():
        await research_command(
            argparse.Namespace(
                verbose=False,
                query="What does alpha do?",
                path_filter=path,
                previous_query=None,
            ),
            config,
        )


@asynccontextmanager
async def _hold_discovery(
    server: HttpMCPServer,
    patch: pytest.MonkeyPatch,
    scan: asyncio.Task | None = None,
    *,
    after_listing: bool = False,
):
    """Pause a real scan before or after listing so live work can overlap it."""
    entered = asyncio.Event()
    resume = asyncio.Event()
    coordinator = _services(server).indexing_coordinator
    discover = coordinator._discover_files

    async def held(*args, **kwargs):
        files = await discover(*args, **kwargs) if after_listing else None
        entered.set()
        await resume.wait()
        return files if files is not None else await discover(*args, **kwargs)

    with patch.context() as scoped:
        scoped.setattr(coordinator, "_discover_files", held)
        if scan is None:
            scan = asyncio.create_task(_scan(server))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            yield resume, scan
        finally:
            resume.set()
            if not scan.cancelled():
                await asyncio.wait_for(scan, 20)


async def test_01_empty_index_distinguishes_build_disabled_and_binary(project, monkeypatch):
    project.indexing.index_unknown_files = True
    async with _server(project) as server:
        expected = f"{WARNING}{EMPTY_REALTIME_DISABLED}\n\n{NO_RESULTS}"
        assert await _search(server) == expected
        _source(project, "binary.bin").write_bytes(b"\x00\x00\xff")
        async with _hold_discovery(server, monkeypatch) as (_, scan):
            assert await _search(server) == f"{WARNING}{BUILDING}\n\n{NO_RESULTS}"
            scan.cancel()
            with pytest.raises(asyncio.CancelledError):
                await scan
        cancelled_answer = await _search(server)
        assert "The index is empty" in cancelled_answer and SCAN not in cancelled_answer
        await _scan(server)
        answer = await _search(server)
        assert NO_CONTENT in answer
        assert "chunkhound index" not in answer
    async with _server(project) as server:
        db = _db(server)
        rows = db.execute_query("SELECT skip_reason FROM files")
        assert len(rows) == 1 and rows[0]["skip_reason"] is not None
        assert db.execute_query("SELECT count(*) AS n FROM chunks")[0]["n"] == 0
        assert await _search(server) == f"{WARNING}{NO_CONTENT}\n\n{NO_RESULTS}"


def _commit_git_diff(config: Config, changed_file: Path | None = None) -> None:
    """Create a revision with a parent and optionally one changed source."""
    git = ["git", "-C", str(_root(config))]
    subprocess.run([*git, "init"], check=True, timeout=10, capture_output=True)
    git.extend([
        "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "-c", "commit.gpgsign=false",
    ])
    subprocess.run(
        [*git, "commit", "--allow-empty", "-m", "parent"],
        check=True, timeout=10, capture_output=True,
    )
    if changed_file is not None:
        subprocess.run(
            [*git, "add", "--", str(changed_file)],
            check=True, timeout=10, capture_output=True,
        )
    subprocess.run(
        [*git, "commit", "--allow-empty", "-m", "diff"],
        check=True, timeout=10, capture_output=True,
    )


async def test_mcp_search_miss_during_first_scan(project, monkeypatch):
    project.mcp.realtime_indexing = True

    async with _server(project) as server:
        assert server._scan_task is not None
        async with _hold_discovery(server, monkeypatch, server._scan_task):
            answer = await _search(server, query=MISSING_QUERY)

    assert answer == f"{WARNING}{BUILDING}\n\n{NO_RESULTS}"


async def test_mcp_search_miss_keeps_notice_when_first_scan_finishes_before_rendering(
    project, monkeypatch
):
    project.mcp.realtime_indexing = True
    async with _server(project) as server:
        assert server._scan_task is not None
        hold = _hold_discovery(server, monkeypatch, server._scan_task)
        async with hold as (resume, scan):
            db = _db(server)
            search = db.search_regex_async

            async def finish_scan_after_read(
                *args: Any, **kwargs: Any
            ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
                """Let discovery see a file only after DuckDB returned an empty page."""
                result = await search(*args, **kwargs)
                _source(project, "good.py")
                resume.set()
                await asyncio.wait_for(scan, timeout=20)
                return result

            with monkeypatch.context() as patch:
                patch.setattr(db, "search_regex_async", finish_scan_after_read)
                answer = await _search(server, query=MISSING_QUERY)

        assert answer == f"{WARNING}{FIRST_NOTICE}\n\n{NO_RESULTS}"
        assert await _search(server, query=MISSING_QUERY) == NO_RESULTS


async def test_stdio_search_miss_before_record_startup_keeps_first_scan_notice(
    project, monkeypatch
):
    from chunkhound.mcp_server.stdio import StdioMCPServer

    project.mcp.realtime_indexing = True
    startup_entered = asyncio.Event()
    resume_startup = asyncio.Event()
    record_startup = IndexGapState.record_startup

    async def hold_startup(state: IndexGapState, provider: DuckDBProvider) -> None:
        """Let the tool read the empty index before startup observes it."""
        startup_entered.set()
        await resume_startup.wait()
        await record_startup(state, provider)

    monkeypatch.setattr(IndexGapState, "record_startup", hold_startup)
    server = StdioMCPServer(project, args=argparse.Namespace(path=_root(project)))
    async with server.server_lifespan():
        await asyncio.wait_for(startup_entered.wait(), timeout=10)
        assert server._deferred_start_task is not None
        deferred_start = server._deferred_start_task
        db = _db(server)
        search = db.search_regex_async

        async def finish_startup_after_read(
            *args: Any, **kwargs: Any
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            """Finish the initial scan between retrieval and the second check."""
            result = await search(*args, **kwargs)
            _source(project, "good.py")
            resume_startup.set()
            await asyncio.wait_for(deferred_start, timeout=15)
            assert server._scan_task is not None
            await asyncio.wait_for(server._scan_task, timeout=20)
            return result

        with monkeypatch.context() as patch:
            patch.setattr(db, "search_regex_async", finish_startup_after_read)
            answer = await _search(server)

        assert answer == f"{WARNING}{FIRST_NOTICE}\n\n{NO_RESULTS}"
        next_answer = await _search(server)
        assert "good.py" in next_answer and WARNING not in next_answer


@pytest.mark.parametrize(
    ("read_only", "realtime", "advice"),
    [
        pytest.param(True, True, EMPTY_READ_ONLY, id="read-only"),
        pytest.param(False, False, EMPTY_REALTIME_DISABLED, id="realtime-disabled"),
        pytest.param(True, False, EMPTY_READ_ONLY, id="read-only-wins"),
    ],
)
async def test_mcp_empty_index_advice_names_the_mode(project, read_only, realtime, advice):
    if read_only:
        async with _server(project):
            pass
    project.database.read_only = read_only
    project.mcp.realtime_indexing = realtime

    async with _server(project) as server:
        answer = await _search(server, commit_hash="HEAD")

    assert answer == (
        f"{WARNING}{advice}\n\n"
        f"{WARNING}Regex search ignores git diff params (commit_hash); "
        f"searching the indexed corpus instead.\n\n{NO_RESULTS}"
    )


async def test_mcp_empty_index_advice_is_set_before_deferred_start(project, monkeypatch):
    project.mcp.realtime_indexing = True
    entered = asyncio.Event()
    resume = asyncio.Event()
    start = MCPServerBase._deferred_connect_and_start

    async def hold_deferred_start(server: MCPServerBase, target_path: Path) -> None:
        """Keep deferred startup from running until the tool has answered."""
        entered.set()
        await resume.wait()
        await start(server, target_path)

    monkeypatch.setattr(MCPServerBase, "_deferred_connect_and_start", hold_deferred_start)
    async with _server(project, wait_for_deferred_start=False) as server:
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            services = _services(server)
            state = services.indexing_coordinator.index_gaps
            assert state.empty_index_advice == EMPTY_SERVER

            answer = await _search(server)
        finally:
            resume.set()

    assert answer == f"{WARNING}{EMPTY_SERVER}\n\n{NO_RESULTS}"


async def test_mcp_search_after_scanning_an_empty_directory(project):
    async with _server(project) as server:
        await _scan(server)

        answer = await _search(server)

    assert answer == f"{WARNING}{NO_CONTENT}\n\n{NO_RESULTS}"


@pytest.mark.parametrize("diff_only", [False, True], ids=["index", "commit-hash"])
async def test_mcp_research_warns_only_when_it_reads_the_empty_index(project, diff_only):
    if diff_only:
        _commit_git_diff(project)
    options = {"commit_hash": "HEAD"} if diff_only else {}

    async with _server(project) as server:
        answer = await _research(server, **options)

    expected = EMPTY_RESEARCH_ANSWER
    if not diff_only:
        expected = f"{WARNING}{EMPTY_REALTIME_DISABLED}\n\n{expected}"
    assert answer == expected


async def test_mcp_semantic_search_of_empty_diff_ignores_empty_index(project):
    _commit_git_diff(project)

    async with _server(project) as server:
        answer = await _search(
            server, "semantic", commit_range="HEAD~1..HEAD", vector_source="diff"
        )

    assert answer == NO_RESULTS


@pytest.mark.parametrize(
    ("populated", "single_hop"),
    [
        pytest.param(False, False, id="empty"),
        pytest.param(True, False, id="filled"),
        pytest.param(False, True, id="single-hop-last-n-zero"),
    ],
)
async def test_cli_search_miss_warns_only_for_an_empty_index(
    project, monkeypatch, capsys, populated, single_hop
):
    async with _server(project) as server:
        if populated:
            await _seed(server)
    capsys.readouterr()

    await _cli_search(
        project,
        regex=not single_hop,
        single_hop=single_hop,
        query=MISSING_QUERY,
        last_n_commits=0 if single_hop else None,
    )

    output = capsys.readouterr().out
    search_type = "semantic" if single_hop else "regex"
    assert f"No results found for {search_type} search: '{MISSING_QUERY}'" in output
    if populated:
        assert WARNING not in output and "[WARN]" not in output
    else:
        assert f"[WARN] {EMPTY_CLI}" in output.splitlines()
        assert WARNING not in output
        assert output.index(EMPTY_CLI) < output.index("No results found")


@pytest.mark.parametrize("diff_only", [False, True], ids=["index", "commit-hash"])
async def test_cli_research_warns_only_when_it_reads_the_empty_index(
    project, monkeypatch, capsys, diff_only
):
    if diff_only:
        _commit_git_diff(project)
    async with _server(project):
        pass
    monkeypatch.setenv("CHUNKHOUND_QUICKRESEARCH_QUIET", "1")
    args = argparse.Namespace(
        verbose=False,
        query="What does alpha do?",
        path_filter=None,
        previous_query=None,
        commit_hash="HEAD" if diff_only else None,
    )
    capsys.readouterr()

    with _close_cli_databases():
        await research_command(args, project)

    expected = EMPTY_RESEARCH_ANSWER.rstrip()
    if not diff_only:
        expected = f"[WARN] {EMPTY_CLI}\n\n{expected}"
    assert capsys.readouterr().out.strip() == expected


@pytest.mark.parametrize("quiet", [False, True], ids=["normal", "quiet"])
async def test_cli_research_keeps_plain_notices_on_stdout_and_preserves_answer(
    project: Config,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    quiet: bool,
) -> None:
    if quiet:
        monkeypatch.setenv("CHUNKHOUND_QUICKRESEARCH_QUIET", "1")
    answer_line = f"{WARNING}This line belongs to the answer."
    model_answer = f"{answer_line}\n\n{_ResearchModel.answer}"
    monkeypatch.setattr(_ResearchModel, "answer", model_answer)
    notice = f"{PARSE}: `bad.py`."
    async with _server(project) as server:
        await _seed(server)
        await _skip_row(_db(server), "bad.py", "timeout")
        mcp = await _research(server)
    capsys.readouterr()

    await _cli_research(project)

    assert mcp.startswith(f"{WARNING}{notice}\n\n{answer_line}\n")
    captured = capsys.readouterr()
    mcp_answer = mcp.split("\n\n", 1)[1].rstrip()
    assert captured.out.rstrip().endswith(f"[WARN] {notice}\n\n{mcp_answer}")
    assert captured.out.count(notice) == 1
    assert notice not in captured.err


@pytest.mark.parametrize("gap", [True, False], ids=["with-gap", "healthy"])
async def test_cli_research_unmatched_path_logs_traceback_only_without_notice(
    project: Config, capsys: pytest.CaptureFixture[str], gap: bool
) -> None:
    async with _server(project) as server:
        if gap:
            await _skip_row(_db(server), "other/good.py", "binary_file")
        else:
            await _seed(server, "other/good.py")
    capsys.readouterr()
    logs = StringIO()
    sink = logger.add(logs, level="ERROR", diagnose=False)
    try:
        with pytest.raises(SystemExit) as error:
            await _cli_research(project, path="missing")
    finally:
        logger.remove(sink)

    assert error.value.code == 1
    captured = capsys.readouterr()
    assert "Research failed: path 'missing' matches no indexed file." in captured.out
    expected = "Top-level directories: other/"
    if gap:
        expected += f"\n\n{NO_CONTENT}"
    assert captured.out.rstrip().endswith(expected)
    assert WARNING not in captured.out + captured.err + logs.getvalue()
    assert ("Traceback (most recent call last):" in logs.getvalue()) is (not gap)


async def test_02_scan_timeout_warns_above_hits_until_repaired(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        bad = await _seed(server, "broken.py")
        bad.write_text(SOURCE + "# changed size\n", encoding="utf-8")
        with monkeypatch.context() as patch:
            _scan_parse_failure(patch, bad)
            await _scan(server)
        for _ in range(2):
            answer = await _search(server)
            assert answer.startswith(f"{WARNING}{PARSE}: `broken.py`.")
            assert "good.py" in answer
    async with _server(project) as server:
        assert PARSE in await _search(server)
        _source(project, "broken.py", SOURCE + "# repaired with new bytes\n")
        await _scan(server)
        answer = await _search(server)
        assert "broken.py" in answer and WARNING not in answer


async def test_03_retained_chunks_and_out_of_scope_parse_failures_stay_silent(project):
    async with _server(project) as server:
        good = await _seed(server, "src/good.py")
        await _db(server).record_skipped_file_async(
            "src/good.py", good.name, ".py", good.stat().st_size, good.stat().st_mtime,
            "python", compute_file_hash(good), "timeout",
        )
        answer = await _search(server)
        assert "good.py" in answer and WARNING not in answer
        await _skip_row(_db(server), "elsewhere/bad.py", "parse_error: failed")
        assert PARSE in await _search(server)
        live = _source(project, "elsewhere/live.py")
        _services(server).indexing_coordinator.index_gaps.live_failures.add(live)
        assert WARNING not in await _search(server, path="src")


@pytest.mark.parametrize("failure", ["parse", "store", "exception", "retry"])
async def test_04_live_failures_warn_only_after_work_fails(project, monkeypatch, failure):
    async with _server(project) as server:
        await _seed(server)
        new = _source(project, "new.py")
        worker = _worker(server)
        coordinator = _services(server).indexing_coordinator
        if failure in {"retry", "exception"}:
            entered = asyncio.Event()

            async def fail_store(*args, **kwargs):
                entered.set()
                if failure == "retry":
                    raise DatabaseTemporarilyUnavailableError("test store busy")
                raise RuntimeError("test store error")

            async def drain() -> None:
                """Let the worker finish handling a failing mutation."""
                await asyncio.wait_for(entered.wait(), 5)
                await asyncio.sleep(0)

            worker._RETRY_BASE_DELAY_SECONDS = 30
            loop_task = asyncio.create_task(worker._process_loop())
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(coordinator, "_store_parsed_results", fail_store)
                    if failure == "retry":
                        await worker._enqueue_mutation(worker._build_mutation("change", new))
                        await drain()
                        assert WARNING not in await _search(server)
                        entered.clear()
                    await worker._enqueue_mutation(
                        worker._build_mutation("scan", new, retry_count=worker._MAX_RETRY_BUDGET)
                    )
                    await drain()
                    assert f"{LIVE} in the index: `new.py`" in await _search(server)
            finally:
                loop_task.cancel()
                with suppress(asyncio.CancelledError):
                    await loop_task
                await worker.stop()
        else:
            with monkeypatch.context() as patch:
                if failure == "parse":
                    _live_parse_failure(patch, new)
                else:
                    async def failed_store(*args, **kwargs):
                        return {"errors": [{"error": "store failed"}], "total_chunks": 0}

                    patch.setattr(coordinator, "_store_parsed_results", failed_store)
                await _live(worker, new)
            assert f"{LIVE} in the index: `new.py`" in await _search(server)
        await _live(worker, new)
        assert WARNING not in await _search(server)


async def test_04_live_chosen_skip_clears_a_previous_failure(project, monkeypatch):
    project.indexing.index_unknown_files = True
    async with _server(project) as server:
        await _seed(server)
        new = _source(project, "new.bin")
        worker = _worker(server)
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, new)
            await _live(worker, new)
        assert LIVE in await _search(server)
        new.write_bytes(b"\x00\x00\xff")
        await _live(worker, new)
        assert WARNING not in await _search(server)


async def test_05_failed_scan_survives_retry_and_research_keeps_before(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        _source(project, "extra.py")
        coordinator = _services(server).indexing_coordinator

        failure = "forced compaction failure\nsecond line of the scan error"

        async def fail_compaction() -> dict[str, str]:
            return {"status": "error", "error": failure}

        with monkeypatch.context() as patch:
            patch.setattr(coordinator, "compact_database_with_metrics", fail_compaction)
            with pytest.raises(RuntimeError) as failed:
                await _scan(server)
        first_line, second_line = failure.splitlines()
        assert failure in str(failed.value)
        status = json.loads(await _call(server, "daemon_status"))
        assert status["scan_progress"]["scan_error"] == str(failed.value)
        notice = WARNING + SCAN
        hit = await _search(server)
        assert hit.split("\n\n", 1)[0] == notice and "good.py" in hit
        assert first_line not in hit and second_line not in hit
        assert await _search(server, query=MISSING_QUERY) == f"{notice}\n\n{NO_RESULTS}"

        async with _hold_discovery(server, monkeypatch) as (resume, retry):
            hit = await _search(server)
            assert hit.split("\n\n", 1)[0] == notice and "good.py" in hit
            assert first_line not in hit and second_line not in hit
            miss = await _search(server, query=MISSING_QUERY)
            assert miss == f"{notice}\n\n{NO_RESULTS}"
            model = server.llm_manager.get_synthesis_provider()

            async def finish_retry():
                resume.set()
                await asyncio.wait_for(retry, 20)

            model.on_completion = finish_retry
            answer = await _research(server)
            assert answer.startswith(WARNING + SCAN)
            assert ANSWER in answer
        assert SCAN not in await _research(server)
        assert WARNING not in await _search(server)
        assert await _search(server, query=MISSING_QUERY) == NO_RESULTS


@pytest.mark.parametrize("error", ["parse error", TIMEOUT])
async def test_05_scans_do_not_clear_live_failures(project, monkeypatch, error):
    async with _server(project) as server:
        await _seed(server)
        worker = _worker(server)
        new = (
            await _seed(server, "new.json")
            if error == TIMEOUT
            else _source(project, "new.py")
        )
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, new, error)
            await _live(worker, new)
        assert LIVE in await _search(server)
        await _scan(server)
        assert LIVE in await _search(server)
        assert LIVE in await _research(server)
        if error == TIMEOUT:
            await _db(server).delete_file_completely_async(str(new))
            assert LIVE in await _search(server)
            assert LIVE in await _research(server)
            new.write_text(
                JSON_SOURCE.replace("value", "changed value"), encoding="utf-8"
            )
            await _scan(server)
            assert LIVE in await _search(server)
            assert LIVE in await _research(server)
            new.write_text(LARGE_CONFIG, encoding="utf-8")
            await _scan(server)
            assert LIVE in await _search(server)
            assert LIVE in await _research(server)
            new.write_text(JSON_SOURCE, encoding="utf-8")
        await _live(worker, new)
        await _generate_missing_vectors(server)
        assert WARNING not in await _search(server)
        assert WARNING not in await _research(server)


async def test_05_parse_failure_takes_precedence_over_live_timeout(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        new = _source(project, "new.py")
        await _skip_row(_db(server), "new.py", "parse_error: failed")
        assert PARSE in await _search(server)
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, new, TIMEOUT)
            await _live(_worker(server), new)
        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{PARSE}: `new.py`.")
        assert LIVE not in answer and answer.count(WARNING) == 1
        await _db(server).delete_file_completely_async(str(new))
        assert LIVE in await _search(server)


@pytest.mark.parametrize("batch", [False, True])
async def test_05_confirmed_live_delete_clears_failure_even_if_path_returns(project, monkeypatch, batch):
    async with _server(project) as server:
        file = await _seed(server, "new.py")
        worker = _worker(server)
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, file)
            await _live(worker, file)
        assert LIVE in await _search(server)
        file.unlink()
        if batch:
            other = await _seed(server, "other.py")
            other.unlink()
            await worker._process_delete_batch([
                (worker._build_mutation("delete", file), True),
                (worker._build_mutation("delete", other), True),
            ])
        else:
            await worker.remove_file(file)
        _source(project, "new.py")
        assert LIVE not in await _search(server)


@pytest.mark.parametrize(
    ("route", "error"),
    [
        ("single", RuntimeError),
        ("single", DuckDBTransactionConflictError),
        ("single", DatabaseCompactionInProgressError),
        ("batch", RuntimeError),
        ("batch", DuckDBTransactionConflictError),
        ("batch", DatabaseCompactionInProgressError),
        ("directory", RuntimeError),
        ("directory", DatabaseCompactionInProgressError),
    ],
)
async def test_terminal_live_deletes_warn_while_their_rows_remain(
    project, monkeypatch, route, error
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        file.unlink()
        worker = _worker(server)
        budget = worker._MAX_RETRY_BUDGET

        def fail(*args, **kwargs):
            raise error("delete failed")

        async def fail_async(*args, **kwargs):
            fail()

        expected = f"{LIVE} in the index: `old/a.py`."
        if route == "batch":
            other = await _seed(server, "old/b.py")
            other.unlink()
            monkeypatch.setattr(_db(server), "delete_files_batch_async", fail_async)
            await worker._process_delete_batch([
                (worker._build_mutation("delete", file, retry_count=budget), True),
                (worker._build_mutation("delete", other, retry_count=budget), True),
            ])
            expected = (
                "2 files failed to update live and may be missing or outdated "
                "in the index: `old/a.py`, `old/b.py`."
            )
        elif route == "directory":
            file.parent.rmdir()
            monkeypatch.setattr(_db(server), "list_file_paths_under_directory", fail)
            mutation = worker._build_mutation("dir_delete", file.parent, retry_count=budget)
            await worker._process_deleted_directory_mutation(mutation)
        else:
            monkeypatch.setattr(_db(server), "delete_file_completely_async", fail_async)
            mutation = worker._build_mutation("delete", file, retry_count=budget)
            await worker._process_delete_mutation(mutation, owned_when_dequeued=True)

        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{expected}\n\n")
        assert "good.py" in answer


@pytest.mark.parametrize("error", [DuckDBTransactionConflictError, DatabaseCompactionInProgressError])
async def test_retriable_batch_delete_only_warns_for_exhausted_paths(project, monkeypatch, error):
    async with _server(project) as server:
        await _seed(server)
        exhausted = await _seed(server, "exhausted.py")
        retrying = await _seed(server, "retrying.py")
        exhausted.unlink()
        retrying.unlink()
        worker = _worker(server)
        worker._RETRY_BASE_DELAY_SECONDS = 60

        async def fail(*args, **kwargs):
            raise error("still busy")

        monkeypatch.setattr(_db(server), "delete_files_batch_async", fail)
        try:
            await worker._process_delete_batch([
                (worker._build_mutation("delete", exhausted, retry_count=worker._MAX_RETRY_BUDGET), True),
                (worker._build_mutation("delete", retrying), True),
            ])
            answer = await _search(server)
        finally:
            await worker._transient_tasks.cancel_all()

        assert answer.startswith(f"{WARNING}{LIVE} in the index: `exhausted.py`.\n\n")
        assert "retrying.py" in answer and "good.py" in answer


@pytest.mark.parametrize("route", ["single", "batch"])
@pytest.mark.parametrize("prior_failure", [False, True])
@pytest.mark.parametrize("error", [RuntimeError, DatabaseCompactionInProgressError])
async def test_delete_that_becomes_stale_does_not_change_live_notice(
    project, monkeypatch, route, prior_failure, error
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old.py")
        files = [file]
        if route == "batch":
            files.append(await _seed(server, "other.py"))
        worker = _worker(server)
        entered, resume = asyncio.Event(), asyncio.Event()
        for path in files:
            path.unlink()
            worker._record_accepted_event("deleted", path)

        async def fail(*args, **kwargs):
            if not first_attempt:
                entered.set()
                await resume.wait()
            raise error("delete failed")

        first_attempt = prior_failure
        method = "delete_file_completely_async" if route == "single" else "delete_files_batch_async"
        monkeypatch.setattr(_db(server), method, fail)

        async def attempt():
            mutations = [worker._build_mutation(
                "delete", path, retry_count=worker._MAX_RETRY_BUDGET,
                source_generation=worker._current_source_generation(path),
            ) for path in files]
            if route == "single":
                await worker._process_delete_mutation(mutations[0], owned_when_dequeued=True)
            else:
                await worker._process_delete_batch([(mutation, True) for mutation in mutations])

        if prior_failure:
            await attempt()
        first_attempt = False
        before = await _search(server)
        task = asyncio.create_task(attempt())
        try:
            await asyncio.wait_for(entered.wait(), 10)
            for path in files:
                _source(project, path.name)
                worker._record_accepted_event("created", path)
        finally:
            resume.set()
            await asyncio.wait_for(task, 10)

        assert await _search(server) == before
        assert ("failed to update live" in before) == prior_failure


@pytest.mark.parametrize("repair", ["live-update", "live-delete", "scan"])
async def test_failed_file_delete_follows_the_row_not_the_filesystem(
    project, monkeypatch, repair
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old.py")
        file.unlink()
        worker = _worker(server)

        async def fail(*args, **kwargs):
            raise RuntimeError("delete failed")

        with monkeypatch.context() as patch:
            patch.setattr(_db(server), "delete_file_completely_async", fail)
            await worker._process_delete_mutation(
                worker._build_mutation("delete", file), owned_when_dequeued=True
            )
        _source(project, file.name, SOURCE + "# recreated\n")
        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{LIVE} in the index: `old.py`.\n\n")

        if repair == "live-update":
            await _live(worker, file)
        else:
            file.unlink()
            if repair == "scan":
                await _scan(server)
                _source(project, file.name)
                assert LIVE not in await _search(server)
                await _scan(server)
                assert LIVE in await _search(server)
            else:
                await worker.remove_file(file)
                await _seed(server, file.name)

        assert (LIVE in await _search(server)) == (repair == "scan")


async def test_live_update_of_differently_cased_path_keeps_failed_delete_notice(
    project, monkeypatch
):
    async with _server(project) as server:
        deleted = await _seed(server, "Old.py")
        deleted.unlink()
        worker = _worker(server)

        async def fail(*args, **kwargs):
            raise RuntimeError("delete failed")

        with monkeypatch.context() as patch:
            patch.setattr(_db(server), "delete_file_completely_async", fail)
            await worker._process_delete_mutation(
                worker._build_mutation("delete", deleted), owned_when_dequeued=True
            )
        notice = f"{WARNING}{LIVE} in the index: `Old.py`.\n\n"
        assert (await _search(server)).startswith(notice)
        replacement = _source(project, "old.py", SOURCE + "# replacement\n")

        await _live(worker, replacement)

        answer = await _search(server)
        assert answer.startswith(notice)
        assert "## `old.py`" in answer


@pytest.mark.parametrize("directory", ["old", "old_%'"])
async def test_failed_directory_delete_warns_only_for_remaining_unconfirmed_rows(
    project, monkeypatch, directory
):
    async with _server(project) as server:
        file = await _seed(server, f"{directory}/a.py")
        await _seed(server, f"{directory}/sub/b.py")
        await _seed(server, "old_2/x.py")
        await _seed(server, "old-x.py")
        await _seed(server, "oldZanything'/x.py")
        file.parent.rename(_root(project).parent / "renamed")
        worker = _worker(server)
        cleanup = worker._build_mutation("dir_delete", file.parent)

        def fail(*args, **kwargs):
            raise RuntimeError("directory lookup failed")

        with monkeypatch.context() as patch:
            patch.setattr(_db(server), "list_file_paths_under_directory", fail)
            await worker._process_deleted_directory_mutation(cleanup)
        _source(project, f"{directory}/a.py", SOURCE + "# recreated\n")
        answer = await _search(server)
        assert answer.split("\n\n", 1)[0] == (
            f"{WARNING}2 files failed to update live and may be missing or outdated "
            f"in the index: `{directory}/a.py`, `{directory}/sub/b.py`."
        )
        scoped = await _search(server, path=f"{directory}/sub")
        assert scoped.startswith(f"{WARNING}{LIVE} in the index: `{directory}/sub/b.py`.\n\n")
        assert f"`{directory}/a.py`" not in scoped

        await _live(worker, file)

        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{LIVE} in the index: `{directory}/sub/b.py`.\n\n")
        await worker._process_deleted_directory_mutation(
            worker._build_mutation("dir_delete", file.parent)
        )
        answer = await _search(server)
        assert answer.split("\n\n", 1)[0] == (
            f"{WARNING}{LIVE} in the index: `{directory}/sub/b.py`."
        )
        children = [worker.file_queue.get_nowait()[2] for _ in range(2)]
        sibling = next(child for child in children if child.path.name == "b.py")
        mutation, owned = worker._prepare_dequeued_mutation(sibling)
        await worker._process_delete_mutation(mutation, owned_when_dequeued=owned)
        assert _db(server).get_file_by_path(f"{directory}/sub/b.py") is None
        assert WARNING not in await _search(server)


@asynccontextmanager
async def _hold_delete_retry(
    worker: RealtimeIndexingService, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[asyncio.Event]:
    """Keep a scheduled retry pending until the test releases it."""
    resume = asyncio.Event()
    retry = worker._retry_mutation_after_delay

    async def held(mutation, delay_seconds, *, wait_for_release=False):
        """Defer requeueing without changing retry ownership or the budget."""
        await resume.wait()
        await retry(mutation, 0, wait_for_release=wait_for_release)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_retry_mutation_after_delay", held)
        try:
            yield resume
        finally:
            await worker._transient_tasks.cancel_all()


@pytest.mark.parametrize("conflict", [False, True], ids=["queued", "conflict-retry"])
async def test_failed_directory_delete_warns_until_queued_child_is_deleted(
    project, monkeypatch, conflict
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        file.unlink()
        file.parent.rmdir()
        db = _db(server)
        worker = _worker(server)
        cleanup = worker._build_mutation("dir_delete", file.parent)
        notice = f"{WARNING}{LIVE} in the index: `old/a.py`.\n\n{NO_RESULTS}"

        def fail_lookup(*args):
            raise RuntimeError("could not find children to delete")

        async def fail_delete(*args):
            raise DuckDBTransactionConflictError("delete conflict")

        with monkeypatch.context() as patch:
            patch.setattr(db, "list_file_paths_under_directory", fail_lookup)
            await worker._process_deleted_directory_mutation(cleanup)
        assert await _search(server, query=MISSING_QUERY) == notice

        async with _hold_delete_retry(worker, monkeypatch) as resume:
            await worker._process_deleted_directory_mutation(cleanup)
            if conflict:
                _, _, child = worker.file_queue.get_nowait()
                mutation, owned = worker._prepare_dequeued_mutation(child)
                with monkeypatch.context() as patch:
                    patch.setattr(db, "delete_file_completely_async", fail_delete)
                    await worker._process_delete_mutation(
                        mutation, owned_when_dequeued=owned
                    )
                assert worker.file_queue.empty()

            assert await _search(server, query=MISSING_QUERY) == notice
            resume.set()
            _, _, child = await asyncio.wait_for(worker.file_queue.get(), 10)
            mutation, owned = worker._prepare_dequeued_mutation(child)
            await worker._process_delete_mutation(mutation, owned_when_dequeued=owned)

        assert db.get_file_by_path("old/a.py") is None
        assert await _search(server, query=MISSING_QUERY) == NO_RESULTS


@pytest.mark.parametrize("failure_stage", ["lookup", "children"])
async def test_failed_directory_delete_omits_file_restored_after_delete_event(
    project, monkeypatch, failure_stage
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        await _seed(server, "old/sub/b.py")
        file.parent.rename(_root(project).parent / "renamed")
        worker = _worker(server)
        cleanup = worker._build_mutation("dir_delete", file.parent)
        _source(project, "old/a.py", SOURCE + "# restored\n")
        await _live(worker, file)

        def fail(*args):
            raise RuntimeError("delete failed")

        async def fail_batch(*args):
            fail()

        if failure_stage == "lookup":
            monkeypatch.setattr(_db(server), "list_file_paths_under_directory", fail)
            await worker._process_deleted_directory_mutation(cleanup)
        else:
            await worker._process_deleted_directory_mutation(cleanup)
            assert await _search(server, query=MISSING_QUERY) == NO_RESULTS
            children = [worker.file_queue.get_nowait()[2] for _ in range(2)]
            monkeypatch.setattr(_db(server), "delete_files_batch_async", fail_batch)
            await worker._process_delete_batch([
                worker._prepare_dequeued_mutation(child) for child in children
            ])

        assert await _search(server, query=MISSING_QUERY) == (
            f"{WARNING}{LIVE} in the index: `old/sub/b.py`.\n\n{NO_RESULTS}"
        )


async def test_live_update_started_before_directory_delete_does_not_clear_notice(
    project, monkeypatch
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        file.write_text(SOURCE.replace("a searchable value", "read_before_delete"), encoding="utf-8")
        worker = _worker(server)
        db = _db(server)
        store = db.store_file_result_async
        entered, resume = asyncio.Event(), asyncio.Event()

        async def hold_write(*args, **kwargs):
            entered.set()
            await resume.wait()
            return await store(*args, **kwargs)

        def fail_lookup(*args):
            raise RuntimeError("could not find children to delete")

        monkeypatch.setattr(db, "store_file_result_async", hold_write)
        monkeypatch.setattr(db, "list_file_paths_under_directory", fail_lookup)
        update = asyncio.create_task(_live(worker, file))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            file.unlink()
            file.parent.rmdir()
            await worker._process_deleted_directory_mutation(
                worker._build_mutation("dir_delete", file.parent)
            )
        finally:
            resume.set()
            await asyncio.wait_for(update, 10)

        answer = await _search(server, query="read_before_delete")
        assert answer.startswith(f"{WARNING}{LIVE} in the index: `old/a.py`.\n\n")
        assert "## `old/a.py`" in answer and "read_before_delete" in answer


async def test_coalesced_directory_delete_event_renews_failure_boundary(
    project, monkeypatch
):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        sibling = await _seed(server, "old/sub/b.py")
        directory = file.parent
        directory.rename(_root(project).parent / "renamed")
        worker = _worker(server)
        worker._MAX_RETRY_BUDGET = 1
        worker._debounce_delay = 0

        def busy_lookup(*args):
            raise DatabaseCompactionInProgressError("cleanup could not read rows")

        monkeypatch.setattr(_db(server), "list_file_paths_under_directory", busy_lookup)
        consumer = asyncio.create_task(worker._consume_events())
        try:
            async with _hold_delete_retry(worker, monkeypatch) as resume:
                await worker.event_queue.put(("dir_deleted", directory))
                await asyncio.wait_for(worker.event_queue.join(), 10)
                _, _, first = worker.file_queue.get_nowait()
                mutation, _ = worker._prepare_dequeued_mutation(first)
                await worker._process_deleted_directory_mutation(mutation)
                assert await _search(server, query=MISSING_QUERY) == NO_RESULTS

                _source(project, "old/a.py", SOURCE + "# restored between events\n")
                await worker.event_queue.put(("dir_created", directory))
                await asyncio.wait_for(worker.event_queue.join(), 10)
                _, _, listing = worker.file_queue.get_nowait()
                await worker._index_directory(listing.path)
                _, _, change = await asyncio.wait_for(worker.file_queue.get(), 10)
                await _live(worker, change.path)
                _, _, embed = worker.file_queue.get_nowait()
                assert embed.operation == "embed"

                file.unlink()
                directory.rmdir()
                await worker.event_queue.put(("dir_deleted", directory))
                await asyncio.wait_for(worker.event_queue.join(), 10)
                assert worker.file_queue.empty()
                _source(project, "old/sub/b.py", SOURCE + "# restored after both events\n")
                await _live(worker, sibling)
                _, _, embed = worker.file_queue.get_nowait()
                assert embed.operation == "embed"

                resume.set()
                _, _, retry = await asyncio.wait_for(worker.file_queue.get(), 10)
                mutation, _ = worker._prepare_dequeued_mutation(retry)
                await worker._process_deleted_directory_mutation(mutation)
        finally:
            consumer.cancel()
            with suppress(asyncio.CancelledError):
                await consumer

        assert await _search(server, query=MISSING_QUERY) == (
            f"{WARNING}{LIVE} in the index: `old/a.py`.\n\n{NO_RESULTS}"
        )


async def test_surviving_child_delete_uses_latest_ancestor_event(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "p/sub/a.py")
        sibling = await _seed(server, "p/sub/b.py")
        directory = file.parent.parent
        directory.rename(_root(project).parent / "renamed")
        worker = _worker(server)
        worker._MAX_RETRY_BUDGET = 1
        worker._debounce_delay = 0
        db = _db(server)
        list_paths = db.list_file_paths_under_directory
        retry = worker._retry_mutation_after_delay
        resume_parent, resume_children = asyncio.Event(), asyncio.Event()
        parent_busy = True

        def lookup(prefix):
            if prefix == "p" and parent_busy:
                raise DatabaseCompactionInProgressError("parent cleanup must retry")
            return list_paths(prefix)

        async def conflict(*args):
            raise DuckDBTransactionConflictError("child delete must retry or fail")

        async def hold_retry(mutation, delay_seconds, *, wait_for_release=False):
            """Release the parent cleanup before releasing either child delete."""
            resume = resume_parent if mutation.path == directory else resume_children
            await resume.wait()
            await retry(mutation, 0, wait_for_release=wait_for_release)

        async def send(event, path):
            """Wait until an event has been admitted or coalesced."""
            await worker.event_queue.put((event, path))
            await asyncio.wait_for(worker.event_queue.join(), 10)

        async def take_mutation():
            """Claim the next queued operation as the worker would."""
            _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
            return worker._prepare_dequeued_mutation(queued)

        monkeypatch.setattr(db, "list_file_paths_under_directory", lookup)
        monkeypatch.setattr(db, "delete_files_batch_async", conflict)
        monkeypatch.setattr(worker, "_retry_mutation_after_delay", hold_retry)
        consumer = asyncio.create_task(worker._consume_events())
        try:
            await send("dir_deleted", directory)
            parent, _ = await take_mutation()
            await worker._process_deleted_directory_mutation(parent)
            await send("dir_deleted", file.parent)
            nested, _ = await take_mutation()
            await worker._process_deleted_directory_mutation(nested)
            children = [await take_mutation(), await take_mutation()]
            await worker._process_delete_batch(children)

            _source(project, "p/sub/a.py", SOURCE + "# restored before redeletion\n")
            await send("dir_created", directory)
            listing, _ = await take_mutation()
            await worker._index_directory(listing.path)
            change, _ = await take_mutation()
            await _live(worker, change.path)
            await take_mutation()

            file.unlink()
            file.parent.rmdir()
            directory.rmdir()
            await send("dir_deleted", directory)
            assert worker.file_queue.empty()
            _source(project, "p/sub/b.py", SOURCE + "# restored after redeletion\n")
            await _live(worker, sibling)
            await take_mutation()

            parent_busy = False
            resume_parent.set()
            parent_retry, _ = await take_mutation()
            await worker._process_deleted_directory_mutation(parent_retry)
            assert worker.file_queue.empty()
            resume_children.set()
            child_retries = [await take_mutation(), await take_mutation()]
            await worker._process_delete_batch(child_retries)
        finally:
            consumer.cancel()
            with suppress(asyncio.CancelledError):
                await consumer
            await worker._transient_tasks.cancel_all()

        assert await _search(server, query=MISSING_QUERY) == (
            f"{WARNING}{LIVE} in the index: `p/sub/a.py`.\n\n{NO_RESULTS}"
        )


@pytest.mark.parametrize("prior_failure", [False, True])
async def test_directory_lookup_does_not_clear_failure_recorded_during_lookup(
    project, monkeypatch, prior_failure
):
    async with _server(project) as server:
        await _seed(server)
        worker = _worker(server)
        db = _db(server)
        cleanup = worker._build_mutation("dir_delete", _root(project) / "old")
        entered, resume = Event(), Event()
        list_paths = db.list_file_paths_under_directory
        fail = prior_failure

        def held_lookup(directory):
            if fail:
                raise RuntimeError("directory lookup failed")
            paths = list_paths(directory)
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("overlapping failure did not finish")
            return paths

        monkeypatch.setattr(db, "list_file_paths_under_directory", held_lookup)
        if prior_failure:
            await worker._process_deleted_directory_mutation(cleanup)
        fail = False
        lookup = asyncio.create_task(worker._process_deleted_directory_mutation(cleanup))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            file = await _seed(server, "old/a.py")
            file.unlink()
            fail = True
            await worker._process_deleted_directory_mutation(cleanup)
        finally:
            resume.set()
            await asyncio.wait_for(lookup, 10)

        assert await _search(server, query=MISSING_QUERY) == (
            f"{WARNING}{LIVE} in the index: `old/a.py`.\n\n{NO_RESULTS}"
        )


@pytest.mark.parametrize("route", ["file", "directory"])
async def test_delete_notice_keeps_its_snapshot_during_live_repair(project, monkeypatch, route):
    async with _server(project) as server:
        await _seed(server)
        file = await _seed(server, "old/a.py")
        file.unlink()
        worker = _worker(server)
        db = _db(server)

        def fail(*args, **kwargs):
            raise RuntimeError("delete failed")

        async def fail_async(*args, **kwargs):
            fail()

        with monkeypatch.context() as patch:
            if route == "file":
                patch.setattr(db, "delete_file_completely_async", fail_async)
                await worker._process_delete_mutation(
                    worker._build_mutation("delete", file), owned_when_dequeued=True
                )
            else:
                file.parent.rmdir()
                patch.setattr(db, "list_file_paths_under_directory", fail)
                await worker._process_deleted_directory_mutation(
                    worker._build_mutation("dir_delete", file.parent)
                )
        _source(project, "old/a.py", SOURCE + "# repaired while checking\n")
        read = db.execute_query
        entered, resume = Event(), Event()

        def pause_first_contents_read(sql, params=None):
            if "AS has_chunks" in sql and not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise TimeoutError("repair did not finish")
            return read(sql, params)

        monkeypatch.setattr(db, "execute_query", pause_first_contents_read)
        task = asyncio.create_task(_search(server))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            await _live(worker, file)
        finally:
            resume.set()
            answer = await asyncio.wait_for(task, 10)

        assert answer.startswith(f"{WARNING}{LIVE} in the index: `old/a.py`.\n\n")
        assert WARNING not in await _search(server)


async def test_failed_delete_keeps_the_logical_link_name_and_ignores_outside_paths(
    project, monkeypatch
):
    async with _server(project) as server:
        await _seed(server)
        outside = _root(project).parent / "outside.py"
        outside.write_text(SOURCE, encoding="utf-8")
        file = _root(project) / "link_'%.py"
        file.symlink_to(outside)
        await _skip_row(_db(server), file.name, "binary_file")
        outside.unlink()
        worker = _worker(server)

        async def fail(*args, **kwargs):
            raise OSError("delete failed")

        monkeypatch.setattr(_db(server), "delete_file_completely_async", fail)
        for path in (file, outside):
            await worker._process_delete_mutation(
                worker._build_mutation("delete", path), owned_when_dequeued=True
            )

        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{LIVE} in the index: `{file.name}`.\n\n")
        assert CHECK not in answer and "outside.py" not in answer


async def test_06_discovery_and_scan_failure_leave_public_status_keys_unchanged(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server, "other/good.py")
        original = file_patterns._rust_scan_files_counted

        async def public_keys():
            status = json.loads(await _call(server, "daemon_status"))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=server._build_app()),
                base_url="http://index.test",
            ) as client:
                health = (await client.get("/health")).json()
            return [(set(result), set(result["scan_progress"])) for result in (status, health)]

        await _scan(server)
        keys = await public_keys()

        def partial_walk(*args, **kwargs):
            files, errors = original(*args, **kwargs)
            return files, errors + 1

        with monkeypatch.context() as patch:
            patch.setattr(file_patterns, "_rust_scan_files_counted", partial_walk)
            await _scan(server)
        assert DISCOVERY in await _search(server)
        assert DISCOVERY in await _search(server, path="other")

        async def failed_discovery(*args, **kwargs):
            raise PermissionError("walk failed")

        with monkeypatch.context() as patch:
            patch.setattr(_services(server).indexing_coordinator, "_discover_files", failed_discovery)
            with pytest.raises(DirectoryIndexingError) as failed:
                await _scan(server)
        assert "walk failed" in str(failed.value)
        answer = await _search(server)
        assert DISCOVERY in answer and SCAN in answer and "good.py" in answer
        assert keys == await public_keys()
        await _scan(server)
        assert WARNING not in await _search(server)
        assert keys == await public_keys()


def _report_walk_error(
    patch: pytest.MonkeyPatch, directory: Path, *, unreadable: Path | None = None
) -> None:
    """Inject a tolerated walk error independently of OS permissions."""
    walk = os.walk
    target = directory / "private" if unreadable is None else unreadable

    def partial_walk(top, *, onerror=None, **options):
        """Report an inaccessible child without traversing it."""
        for current, dirs, files in walk(top, onerror=onerror, **options):
            if Path(current) == target.parent and target.name in dirs:
                dirs.remove(target.name)
                if onerror is not None:
                    filename = None if unreadable is None else str(unreadable)
                    onerror(PermissionError(errno.EACCES, "cannot list child", filename))
            yield current, dirs, files

    patch.setattr(os, "walk", partial_walk)


async def test_partial_live_discovery_queues_readable_files_and_warns(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        worker = _worker(server)
        file = _source(project, "new/readable.py")
        (file.parent / "private").mkdir()
        worker._debounce_delay = 0
        _report_walk_error(monkeypatch, file.parent)

        await worker._index_directory(file.parent)

        _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
        assert queued.path == file
        assert (await _search(server)).startswith(f"{WARNING}{DISCOVERY}\n\n")


@pytest.mark.parametrize(
    ("path_filter", "warn"),
    [
        (None, True),
        ("a/", True),
        ("b/", True),
        ("a/b/", True),
        ("a/b/c/", True),
        ("b/c/", True),
        ("a/b/x.py", True),
        ("b/x.py", True),
        ("other/", False),
        ("c/", False),
        ("x.py", False),
        ("ab/", False),
        ("a/bc/", False),
    ],
)
async def test_mcp_search_scopes_unreadable_directory_notice(
    project: Config,
    monkeypatch: pytest.MonkeyPatch,
    path_filter: str | None,
    warn: bool,
) -> None:
    root = _root(project)
    unreadable = root / "a" / "b"
    unreadable.mkdir(parents=True)
    indexed = path_filter or ""
    if not indexed or indexed.endswith("/"):
        indexed += "good.py"
    async with _server(project) as server:
        await _seed(server, f"indexed/{indexed}")
        with monkeypatch.context() as patch:
            _report_walk_error(patch, root / "a", unreadable=unreadable)
            await _worker(server)._index_directory(root / "a")

        answer = await _search(server, path=path_filter, query=MISSING_QUERY)

    expected = f"{WARNING}{DISCOVERY}\n\n" if warn else ""
    assert answer == expected + NO_RESULTS


@pytest.mark.skipif(
    os.name == "nt", reason="Windows cannot store a literal backslash in a name"
)
@pytest.mark.parametrize(
    ("path_filter", "warn"),
    [
        ("a/b/", True),
        ("b/", True),
        ("a/b/x.py", True),
        ("b/x.py", True),
        ("other/", False),
    ],
)
async def test_mcp_search_scopes_unreadable_directory_with_literal_backslash(
    project: Config,
    monkeypatch: pytest.MonkeyPatch,
    path_filter: str,
    warn: bool,
) -> None:
    root = _root(project)
    unreadable = root / r"a\b"
    unreadable.mkdir()
    indexed = path_filter + "good.py" if path_filter.endswith("/") else path_filter
    async with _server(project) as server:
        await _seed(server, f"indexed/{indexed}")
        with monkeypatch.context() as patch:
            _report_walk_error(patch, root, unreadable=unreadable)
            await _worker(server)._index_directory(root)

        answer = await _search(server, path=path_filter, query=MISSING_QUERY)

    expected = f"{WARNING}{DISCOVERY}\n\n" if warn else ""
    assert answer == expected + NO_RESULTS


@pytest.mark.parametrize("location", ["root", "outside"])
async def test_mcp_search_keeps_root_and_outside_discovery_notices(
    project: Config, location: str
) -> None:
    root = _root(project)
    failed = root if location == "root" else root.parent / "outside"
    failed.mkdir(exist_ok=True)
    async with _server(project) as server:
        await _seed(server, "other/good.py")
        _services(server).indexing_coordinator.index_gaps.record_discovery_failures(
            {failed: True}
        )

        answer = await _search(server, path="other", query=MISSING_QUERY)

    assert answer == f"{WARNING}{DISCOVERY}\n\n{NO_RESULTS}"


@pytest.mark.parametrize(
    "unreadable",
    [
        "node_modules",
        "ignored/private",
        pytest.param("other", id="outside-includes-guard"),
    ],
)
async def test_unreadable_directory_notice_uses_excludes_not_includes(
    project, monkeypatch, unreadable
):
    project.indexing.include = ["src/**/*.py"]
    project.indexing.exclude = ["/new/ignored/"]
    project.indexing.exclude_user_supplied = True
    async with _server(project) as server:
        await _seed(server, "src/new/good.py")
        worker = _worker(server)
        worker._debounce_delay = 0
        file = _source(project, "new/src/readable.py")
        directory = _root(project) / "new"
        hidden = directory / unreadable
        hidden.mkdir(parents=True)
        _report_walk_error(monkeypatch, directory, unreadable=hidden)

        await worker._index_directory(directory)

        _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
        assert queued.path == file
        answer = await _search(server, path="new", query=MISSING_QUERY)
        expected = f"{WARNING}{DISCOVERY}\n\n" if unreadable == "other" else ""
        assert answer == expected + NO_RESULTS
        assert worker._collect_supported_files(directory).incomplete is True


@pytest.mark.parametrize(
    "target_suffix", [pytest.param(".py", id="indexable-guard"), ".txt"]
)
async def test_live_discovery_reports_stat_error_for_indexable_entry(
    project, monkeypatch, target_suffix
):
    project.indexing.include = ["*.py"]
    async with _server(project) as server:
        await _seed(server, "other/good.py")
        await _seed(server, "indexed/new/good.py")
        file = _source(project, "new/readable.py")
        hidden = _source(project, f"new/unreadable{target_suffix}")
        worker = _worker(server)
        worker._debounce_delay = 0
        real_stat = Path.stat

        def fail_entry_stat(path, *args, **kwargs):
            if path == hidden and kwargs.get("follow_symlinks", True):
                raise PermissionError(errno.EACCES, "cannot stat entry", str(path))
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", fail_entry_stat)

        await worker._index_directory(file.parent)

        _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
        assert queued.path == file
        expected = f"{WARNING}{DISCOVERY}\n\n" if target_suffix == ".py" else ""
        assert await _search(server, query=MISSING_QUERY) == expected + NO_RESULTS
        scoped = await _search(server, path="new", query=MISSING_QUERY)
        assert scoped == expected + NO_RESULTS
        assert await _search(server, path="other", query=MISSING_QUERY) == NO_RESULTS


@pytest.mark.parametrize(
    ("relative", "is_link", "warn"),
    [
        ("new/other", False, True),
        ("new/ignored/other", False, False),
        ("new/other", True, False),
    ],
    ids=["unknown", "excluded-unknown", "unreadable-link-target"],
)
async def test_live_discovery_checks_type_of_unindexable_entry_with_failed_stat(
    project, monkeypatch, relative, is_link, warn
):
    project.indexing.include = ["src/**/*.py"]
    project.indexing.exclude = ["/new/ignored/"]
    project.indexing.exclude_user_supplied = True
    async with _server(project) as server:
        await _seed(server, "src/good.py")
        file = _source(project, "new/src/readable.py")
        directory = _root(project) / "new"
        hidden = _root(project) / relative
        hidden.mkdir(parents=True)
        worker = _worker(server)
        worker._debounce_delay = 0
        real_scandir, real_stat = os.scandir, Path.stat

        def entry_type(*, follow_symlinks=True):
            """Simulate a type lookup that needs unreadable metadata."""
            if is_link and not follow_symlinks:
                return False
            raise PermissionError(errno.EACCES, "cannot detect entry type", str(hidden))

        @contextmanager
        def scandir(path):
            """Override only the metadata that the walk and the type probe see."""
            with real_scandir(path) as entries:
                yield (
                    SimpleNamespace(
                        name=entry.name,
                        path=entry.path,
                        is_dir=entry_type,
                        is_file=entry_type,
                        is_symlink=lambda: is_link,
                    )
                    if Path(entry.path) == hidden
                    else entry
                    for entry in entries
                )

        def fail_entry_stat(path, *args, **kwargs):
            if path == hidden and kwargs.get("follow_symlinks", True):
                raise PermissionError(errno.EACCES, "cannot stat entry", str(path))
            return real_stat(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", scandir)
            patch.setattr(Path, "stat", fail_entry_stat)
            await worker._index_directory(directory)
            _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
            assert queued.path == file
            expected = f"{WARNING}{DISCOVERY}\n\n" if warn else ""
            assert await _search(server, query=MISSING_QUERY) == expected + NO_RESULTS
            assert worker._collect_supported_files(directory).incomplete is True


@pytest.mark.parametrize(
    "scenario",
    [
        "unchanged",
        "first type listing fails",
        "replaced",
        pytest.param(
            "replaced, modification time restored",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows ctime is creation time"
            ),
        ),
        pytest.param(
            "parent becomes unreadable",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="Windows chmod does not revoke read access"
            ),
        ),
    ],
)
async def test_live_discovery_reuses_only_current_complete_type_listings(
    project, monkeypatch, scenario
):
    project.indexing.include = ["*.py"]
    async with _server(project) as server:
        await _seed(server, "src/good.py")
        worker = _worker(server)
        worker._debounce_delay = 0
        gaps = worker.services.indexing_coordinator.index_gaps
        directory = _root(project) / "new"
        directory.mkdir()
        unknown = {directory / "00-unknown.txt", directory / "zz-unknown.txt"}
        files = [directory / f"file-{i:02}.txt" for i in range(30)]
        for path in [*unknown, *files[:3]]:
            path.touch()
        link = directory / "link.txt"
        link.symlink_to(_root(project) / "src/good.py")
        original_mode = stat.S_IMODE(os.stat(directory).st_mode)
        unreadable = scenario == "parent becomes unreadable"
        restore_mtime = scenario == "replaced, modification time restored"
        real_scandir, real_stat = os.scandir, Path.stat
        listings = 0
        first_failed: Path | None = None
        first_probe: Path | None = None
        replaced: Path | None = None

        def fail_entry_stat(path: Path, *args, **kwargs) -> os.stat_result:
            """Deny entry metadata without blocking access to the parent."""
            nonlocal first_failed
            if path.parent == directory and kwargs.get("follow_symlinks", True):
                if first_failed is None:
                    first_failed = path
                raise PermissionError(errno.EACCES, "cannot stat entry", str(path))
            return real_stat(path, *args, **kwargs)

        def change_only_ctime(
            before: os.stat_result, change: Callable[[], None]
        ) -> None:
            """Repeat a mutation until even a coarse filesystem records the change."""
            for _ in range(100):
                change()
                after = os.stat(directory)
                if after.st_ctime_ns != before.st_ctime_ns:
                    if after.st_mtime_ns != before.st_mtime_ns:
                        pytest.fail("Directory modification time changed unexpectedly")
                    return
                time.sleep(0.01)
            pytest.fail("Directory change time did not differ after repeated mutations")

        def mutate_parent(path: Path) -> None:
            """Change permissions or replace an entry not yet classified."""
            nonlocal replaced
            if unreadable:
                before = os.stat(directory)
                change_only_ctime(before, lambda: os.chmod(directory, 0))
                return
            if scenario != "replaced" and not restore_mtime:
                return
            replaced = files[1] if path == files[0] else files[0]
            before = os.stat(directory)
            replaced.unlink()
            replaced.mkdir()
            if restore_mtime:
                change_only_ctime(
                    before,
                    lambda: os.utime(
                        directory, ns=(before.st_atime_ns, before.st_mtime_ns)
                    ),
                )
            elif os.stat(directory).st_mtime_ns == before.st_mtime_ns:
                os.utime(
                    directory,
                    ns=(before.st_atime_ns, before.st_mtime_ns - 2_000_000_000),
                )

        def type_probe(entry: os.DirEntry[str]) -> SimpleNamespace:
            """Simulate unknown types and allow changes during classification."""
            path = Path(entry.path)
            # Keep the listed type even on filesystems that resolve it on demand.
            known_file = path not in unknown and entry.is_file(follow_symlinks=False)

            def is_dir(*, follow_symlinks: bool = True) -> bool:
                """Leave the entry's type unknown even to the initial walk."""
                if path in unknown:
                    raise PermissionError(errno.EACCES, "unknown type", str(path))
                return entry.is_dir(follow_symlinks=follow_symlinks)

            def is_file(*, follow_symlinks: bool = True) -> bool:
                """Apply the scenario's change before classifying other entries."""
                nonlocal first_probe
                if first_probe is None:
                    first_probe = path
                    mutate_parent(path)
                if path in unknown:
                    raise PermissionError(errno.EACCES, "unknown type", str(path))
                return entry.is_file() if follow_symlinks else known_file

            return SimpleNamespace(
                name=entry.name,
                path=entry.path,
                is_dir=is_dir,
                is_file=is_file,
                is_symlink=entry.is_symlink,
            )

        @contextmanager
        def scandir(
            path: str | os.PathLike[str] | int,
        ) -> Iterator[Iterator[os.DirEntry[str] | SimpleNamespace]]:
            """Count listings of the scan root and fail the first type listing once."""
            nonlocal listings
            if isinstance(path, int) or Path(path) != directory:
                with real_scandir(path) as entries:
                    yield entries
                return
            listings += 1
            if scenario == "first type listing fails" and listings == 2:
                raise OSError(errno.EIO, "cannot list directory", str(path))
            # Honor the revoked permissions even when running as root.
            if unreadable and stat.S_IMODE(os.stat(path).st_mode) == 0:
                raise PermissionError(errno.EACCES, "cannot list directory", str(path))
            with real_scandir(path) as entries:
                yield (type_probe(entry) for entry in entries)

        async def scan() -> tuple[int, dict[Path, bool]]:
            """Count one live scan's listings and read its recorded notices."""
            nonlocal listings, first_failed, first_probe
            listings = 0
            first_failed = None
            first_probe = None
            await worker._index_directory(directory)
            return listings, {
                path: is_dir
                for path, (is_dir, _) in gaps.live_discovery_failures.items()
            }

        monkeypatch.setattr(os, "scandir", scandir)
        monkeypatch.setattr(Path, "stat", fail_entry_stat)

        try:
            small_count, notices = await scan()
        finally:
            if unreadable:
                os.chmod(directory, original_mode)

        expected = dict.fromkeys(unknown, True)
        if scenario == "first type listing fails":
            assert first_failed is not None
            assert notices in (expected, expected | {first_failed: True})
            return
        if scenario == "replaced" or restore_mtime:
            assert replaced is not None
            assert notices == expected | {replaced: True}
            return
        if unreadable:
            assert first_probe is not None
            all_entries = unknown | {*files[:3], link}
            required = all_entries.copy()
            if first_probe not in unknown:
                required.remove(first_probe)
            assert required <= notices.keys() <= all_entries
            assert all(notices.values())
            return
        assert notices == expected

        for path in files[3:]:
            path.touch()

        large_count, large_notices = await scan()
        repeat_count, repeat_notices = await scan()

        assert large_count == small_count
        assert repeat_count == large_count
        assert large_notices == repeat_notices == expected


@pytest.mark.parametrize(
    ("target", "code", "winerror"),
    [
        ("link", errno.ELOOP, None),
        ("a.py/x", errno.ENOTDIR, None),
        ("link", errno.EINVAL, 1921),
    ],
)
async def test_broken_live_links_do_not_warn_but_keep_discovery_incomplete(
    project, monkeypatch, target, code, winerror
):
    async with _server(project) as server:
        await _seed(server)
        file = _source(project, "new/a.py")
        link = file.parent / "link"
        try:
            link.symlink_to(target)
        except NotImplementedError:
            pytest.skip("symlinks are unavailable")
        except OSError as error:
            if error.errno in {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP}:
                pytest.skip("symlinks are unavailable")
            if getattr(error, "winerror", None) == 1314:
                pytest.skip("symlinks require privileges")
            raise
        worker = _worker(server)
        worker._debounce_delay = 0
        real_stat = Path.stat

        def broken_link_stat(path, *args, **kwargs):
            if path == link and kwargs.get("follow_symlinks", True):
                error = OSError(code, "broken link target", str(path))
                if winerror is not None:
                    error.winerror = winerror
                raise error
            return real_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", broken_link_stat)

        await worker._index_directory(file.parent)

        _, _, queued = await asyncio.wait_for(worker.file_queue.get(), 10)
        assert queued.path == file
        assert await _search(server, query=MISSING_QUERY) == NO_RESULTS
        assert worker._collect_supported_files(file.parent).incomplete is True


@pytest.mark.parametrize("repair", ["relist", "relist-parent", "remove", "replace"])
async def test_live_discovery_notice_ends_when_unreadable_directory_is_resolved(
    project, monkeypatch, repair
):
    async with _server(project) as server:
        await _seed(server)
        directory = _root(project) / "new"
        unreadable = directory / "private"
        unreadable.mkdir(parents=True)
        worker = _worker(server)
        with monkeypatch.context() as patch:
            _report_walk_error(patch, directory, unreadable=unreadable)
            await worker._index_directory(directory)
        assert await _search(server, query=MISSING_QUERY) == (
            f"{WARNING}{DISCOVERY}\n\n{NO_RESULTS}"
        )

        if repair == "relist":
            await worker._index_directory(unreadable)
        elif repair == "relist-parent":
            await worker._index_directory(directory)
        else:
            unreadable.rmdir()
            if repair == "replace":
                unreadable.write_text("no longer a directory", encoding="utf-8")

        assert await _search(server, query=MISSING_QUERY) == NO_RESULTS


@pytest.mark.parametrize("stage", ["collecting", "queueing"])
async def test_live_discovery_exception_warns(project, monkeypatch, stage):
    async with _server(project) as server:
        await _seed(server)
        directory = _source(project, "new/readable.py").parent
        worker = _worker(server)

        def fail_listing(*args, **kwargs):
            raise PermissionError("listing failed")

        async def fail_admission(*args, **kwargs):
            raise OSError("admission failed")

        if stage == "collecting":
            monkeypatch.setattr(worker, "_collect_supported_files", fail_listing)
        else:
            monkeypatch.setattr(worker, "add_file", fail_admission)

        await worker._index_directory(directory)

        assert (await _search(server)).startswith(f"{WARNING}{DISCOVERY}\n\n")


@pytest.mark.parametrize(
    "outcome", ["coalesced", "gone", "replaced-by-file", "cancelled"]
)
async def test_live_discovery_does_not_warn_for_expected_outcomes(
    project, monkeypatch, outcome
):
    async with _server(project) as server:
        await _seed(server)
        file = _source(project, "new/readable.py")
        worker = _worker(server)
        entered = asyncio.Event()

        async def coalesced(*args, **kwargs):
            entered.set()
            return False

        async def wait_for_cancellation(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        if outcome in {"gone", "replaced-by-file"}:
            file.unlink()
            file.parent.rmdir()
            if outcome == "replaced-by-file":
                file.parent.write_text("replacement", encoding="utf-8")
                assert worker._collect_supported_files(file.parent).incomplete is True
        elif outcome == "coalesced":
            monkeypatch.setattr(worker, "add_file", coalesced)
        else:
            monkeypatch.setattr(worker, "add_file", wait_for_cancellation)

        if outcome == "cancelled":
            task = asyncio.create_task(worker._index_directory(file.parent))
            try:
                await asyncio.wait_for(entered.wait(), 10)
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        else:
            await worker._index_directory(file.parent)

        if outcome == "coalesced":
            assert entered.is_set()
        answer = await _search(server)
        assert WARNING not in answer and "good.py" in answer


async def test_older_clean_scan_keeps_live_discovery_notice_until_next_scan(
    project, monkeypatch
):
    async with _server(project) as server:
        await _seed(server)
        async with _hold_discovery(server, monkeypatch, after_listing=True):
            directory = _root(project) / "new"
            (directory / "private").mkdir(parents=True)
            with monkeypatch.context() as patch:
                _report_walk_error(patch, directory)
                await _worker(server)._index_directory(directory)

        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{DISCOVERY}\n\n")
        assert "good.py" in answer
        _source(project, "new/readable.py")
        await _scan(server)
        repaired = await _search(server)
        assert WARNING not in repaired and "new/readable.py" in repaired


async def test_07_complete_rescan_restart_and_chosen_skips_stay_silent(project, monkeypatch):
    project.indexing.index_unknown_files = True
    async with _server(project) as server:
        await _seed(server)
        _source(project, "binary.bin").write_bytes(b"\x00\x00\xff")
        async with _hold_discovery(server, monkeypatch):
            assert WARNING not in await _search(server)
            answer = await _research(server)
            assert ANSWER in answer and WARNING not in answer
        assert WARNING not in await _search(server)
    async with _server(project) as server:
        assert WARNING not in await _search(server)


@pytest.mark.parametrize("tool", ["search", "code_research"])
async def test_08_only_effective_diff_only_queries_omit_notices(project, tool):
    _commit_git_diff(project)
    async with _server(project) as server:
        await _seed(server)
        await _skip_row(_db(server), "bad.py", "timeout")
        options = {"query": "alpha_marker", "type": "semantic"} if tool == "search" else {"query": "What does alpha do?"}
        diff = await _call(server, tool, commit_range="HEAD..HEAD", vector_source="diff", **options)
        assert not diff.startswith('{"error"') and WARNING not in diff
        both = await _call(server, tool, commit_range="HEAD..HEAD", vector_source="both", **options)
        assert both.startswith(WARNING + PARSE)
        assert (await _call(server, tool, vector_source="diff", **options)).startswith(WARNING + PARSE)
        assert (await _search(server, commit_range="HEAD..HEAD")).startswith(WARNING + PARSE)


async def test_09_long_samples_and_a_hit_share_the_mcp_token_budget(project):
    async with _server(project) as server:
        await _seed(server)
        for prefix in "abcd":
            await _skip_row(_db(server), f"{prefix}`\n" + "x" * 4000 + ".py", "timeout")
        _db(server).execute_query("UPDATE chunks SET code = ?", [SOURCE + "x" * (MAX_RESPONSE_TOKENS * 3)])
        answer = await _search(server)
        notice, hits = answer.split("\n\n", 1)
        assert notice.startswith(f"{WARNING}4 files are missing")
        assert "\n" not in notice and notice.count("`") == 6 and notice.count("…") == 3
        assert len(notice) < 650
        assert "good.py" in hits and "alpha_marker" in hits and "truncated" in hits
        assert estimate_tokens(answer) <= MAX_RESPONSE_TOKENS


@pytest.mark.parametrize("error", [BinderException("no skip_reason column"), DatabaseRustPipelineInProgressError("busy")])
async def test_10_failed_query_leaves_other_causes_and_hits(project, monkeypatch, error):
    async with _server(project) as server:
        await _seed(server)
        live = _source(project, "live.py")
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, live)
            await _live(_worker(server), live)
        await _skip_row(_db(server), "interrupted.py", "binary_file")
        _db(server).execute_query("UPDATE files SET modified_time = NULL, content_hash = NULL WHERE path = 'interrupted.py'")
        read = _db(server).execute_query

        def failed_query(sql, params=None):
            if "starts_with" in sql:
                raise error
            return read(sql, params)

        with monkeypatch.context() as patch:
            patch.setattr(_db(server), "execute_query", failed_query)
            answer = await _search(server)
            assert CHECK in answer and INCOMPLETE in answer and LIVE in answer
            assert "good.py" in answer
        answer = await _search(server)
        assert CHECK not in answer and INCOMPLETE in answer and LIVE in answer


async def test_cli_search_renders_gap_and_scope_warnings_without_markdown(project, capsys):
    async with _server(project) as server:
        for repo in ("one", "two"):
            await _seed(server, f"{repo}/tests/good.py")
            (_root(project) / repo / ".git").mkdir()
        await _skip_row(_db(server), "one/tests/bad.py", "timeout")
        mcp = await _search(server, path="tests")
    capsys.readouterr()

    await _cli_search(project, regex=True, path="tests")

    gap = f"{PARSE}: `one/tests/bad.py`."
    scope = (
        "path 'tests' matches files in 2 repositories (one, two). "
        "Include the repository directory to narrow matches; this is not "
        "root-anchored and can also match nested paths in other repositories."
    )
    assert mcp.split("\n\n", 1)[0].splitlines() == [WARNING + gap, WARNING + scope]
    output = capsys.readouterr().out
    warnings = [line for line in output.splitlines() if line.startswith("[WARN] ")]
    assert warnings == ["[WARN] " + gap, "[WARN] " + scope]
    assert WARNING not in output
    assert output.index(scope) < output.index("good.py")


async def test_cli_unmatched_path_error_renders_its_gap_without_markdown(project, capsys):
    async with _server(project) as server:
        await _skip_row(_db(server), "other.py", "binary_file")
        mcp = await _search(server, path="missing")
    capsys.readouterr()

    with pytest.raises(SystemExit) as error:
        await _cli_search(project, regex=True, path="missing")

    assert error.value.code == 1
    message = json.loads(mcp)["error"]["message"]
    assert message.endswith(f"\n\n{WARNING}{NO_CONTENT}")
    captured = capsys.readouterr()
    assert "Search failed: path 'missing' matches no indexed file." in captured.out
    assert captured.out.rstrip().endswith(f"\n\n{NO_CONTENT}")
    assert WARNING not in captured.out and WARNING not in captured.err


async def test_11_cli_semantic_strategy_shows_same_notice(project, capsys):
    async with _server(project) as server:
        await _seed(server)
        await _skip_row(_db(server), "bad.py", "timeout")
    for single_hop in (False, True):
        await _cli_search(project, regex=False, single_hop=single_hop)
        output = capsys.readouterr().out
        assert f"[WARN] {PARSE}: `bad.py`." in output.splitlines()
        assert WARNING not in output
        assert output.index(PARSE) < output.index("good.py")


@pytest.mark.parametrize("failure", ["timeout-written", "timeout-write-failed", "chosen-skip-write-failed"])
async def test_12_live_skips_that_leave_old_chunks_warn_until_repair_or_restart(project, monkeypatch, failure):
    async with _server(project) as server:
        name = "new.json" if failure.startswith("chosen") else "new.py"
        file = await _seed(server, name)
        worker = _worker(server)
        mtime = file.stat().st_mtime
        os.utime(file, (mtime + 2, mtime + 2))

        async def fail_skip_store(*args, **kwargs):
            raise RuntimeError("could not store skip")

        with monkeypatch.context() as patch:
            if failure.startswith("timeout"):
                _live_parse_failure(patch, file, TIMEOUT)
            else:
                file.write_text(LARGE_CONFIG, encoding="utf-8")
            if failure.endswith("write-failed"):
                patch.setattr(_db(server), "record_skipped_file_async", fail_skip_store)
            await _live(worker, file)
            assert LIVE in await _search(server)
            if failure.endswith("write-failed"):
                await _live(worker, file)
        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{LIVE} in the index: `{name}`.")
        assert PARSE not in answer and "alpha_marker" in answer
        if failure != "timeout-written":
            file.write_text(JSON_SOURCE if name.endswith(".json") else SOURCE, encoding="utf-8")
            await _live(worker, file)
            assert WARNING not in await _search(server)
    async with _server(project) as server:
        assert WARNING not in await _search(server)


@pytest.mark.parametrize(
    ("has_chunks", "reason"),
    [(True, None), (False, "timeout"), (False, "parse_error: x")],
)
async def test_13_interrupted_write_warns_in_mcp_and_cli_until_reindexed(
    project, capsys, has_chunks, reason
):
    async with _server(project) as server:
        await _seed(server)
        if has_chunks:
            await _seed(server, "interrupted.py")
        else:
            _source(project, "interrupted.py")
            await _skip_row(_db(server), "interrupted.py", reason)
            before = await _search(server)
            assert before.startswith(f"{WARNING}{PARSE}: `interrupted.py`.\n\n")
            assert INCOMPLETE not in before
            _db(server).execute_query(
                "UPDATE files SET modified_time = NULL, content_hash = ? WHERE path = ?",
                [compute_file_hash(_root(project) / "interrupted.py"), "interrupted.py"],
            )
            assert await _search(server) == before
        _db(server).execute_query("UPDATE files SET modified_time = NULL, content_hash = NULL WHERE path = 'interrupted.py'")
        answer = await _search(server)
        assert answer.startswith(f"{WARNING}{INCOMPLETE} and may be missing or outdated: `interrupted.py`.")
        assert PARSE not in answer and "good.py" in answer
    await _cli_search(project, regex=True)
    output = capsys.readouterr().out
    assert INCOMPLETE in output and "interrupted.py" in output and "good.py" in output
    with _close_cli_databases():
        await research_command(
            argparse.Namespace(
                verbose=False, query="What does alpha do?", path_filter=None,
                previous_query=None,
            ),
            project,
        )
    output = capsys.readouterr().out
    assert f"[WARN] {INCOMPLETE}" in output and ANSWER in output
    async with _server(project) as server:
        await _scan(server)
        assert WARNING not in await _search(server)


@pytest.mark.parametrize("initial", ["empty", "unknown", "filled"])
async def test_14_first_build_warns_even_after_live_hits_before_first_scan(project, monkeypatch, initial):
    if initial == "filled":
        async with _server(project) as server:
            await _seed(server)
    else:
        _source(project, "good.py")
    project.mcp.realtime_indexing = True
    if initial == "unknown":
        read = DuckDBProvider.execute_query
        fail_once = True

        def fail_startup(provider, sql, params=None):
            nonlocal fail_once
            if "AS has_chunks" in sql and fail_once:
                fail_once = False
                raise RuntimeError("startup query failed")
            return read(provider, sql, params)

        monkeypatch.setattr(DuckDBProvider, "execute_query", fail_startup)
    async with _server(project) as server:
        realtime = server.realtime_indexing
        assert realtime is not None
        assert server._scan_task is not None
        async with _hold_discovery(server, monkeypatch, server._scan_task):
            assert await realtime.wait_for_file_indexed(
                _root(project) / "good.py", timeout=10
            )
            answer = await _search(server)
            assert "good.py" in answer
            if initial == "empty":
                assert FIRST in answer
            elif initial == "unknown":
                assert CHECK in answer and FIRST not in answer
            else:
                assert WARNING not in answer
                assert await _search(server, query=MISSING_QUERY) == NO_RESULTS
        assert WARNING not in await _search(server)


@pytest.mark.parametrize(
    ("history", "busy", "has_hit", "notice"),
    [
        ("started-empty", False, True, FIRST_NOTICE),
        ("started-empty", True, True, FIRST_NOTICE),
        ("not-observed-at-startup", True, True, FIRST_NOTICE),
        ("not-observed-at-startup", True, False, EMPTY_REALTIME_DISABLED),
        ("failed", True, True, SCAN),
        ("succeeded", True, True, None),
    ],
)
async def test_live_first_hit_during_search_replaces_empty_notice(
    project, monkeypatch, history, busy, has_hit, notice
):
    async with _server(project) as server:
        db = _db(server)
        coordinator = _services(server).indexing_coordinator
        if history == "started-empty":
            await coordinator.index_gaps.record_startup(db)
        if history == "succeeded":
            await _scan(server)
        if history == "failed":
            async def fail_discovery(*args, **kwargs):
                raise OSError("scan failed")

            with monkeypatch.context() as patch:
                patch.setattr(coordinator, "_discover_files", fail_discovery)
                with pytest.raises(DirectoryIndexingError):
                    await _scan(server)
        if busy:
            _make_second_contents_check_busy(monkeypatch, db)
        file = _source(project, "good.py")
        worker = _worker(server)
        search = db.search_regex_async

        async def search_after_live_update(
            *args: Any, **kwargs: Any
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            """Store the first chunks after the gap check but before retrieval."""
            await _live(worker, file)
            return await search(*args, **kwargs)

        monkeypatch.setattr(db, "search_regex_async", search_after_live_update)

        answer = await _search(server, query="alpha_marker" if has_hit else MISSING_QUERY)

        assert answer.count(WARNING) == (0 if notice is None else 1)
        if notice is not None:
            assert answer.startswith(f"{WARNING}{notice}\n\n")
        assert ("good.py" if has_hit else NO_RESULTS) in answer


def _make_second_contents_check_busy(patch, db):
    """Allow retrieval to finish while the later contents read reports busy."""
    read = db.execute_query
    observed_contents = 0

    def read_with_busy_after(sql, params=None):
        nonlocal observed_contents
        if "AS has_chunks" in sql:
            observed_contents += 1
            if observed_contents == 2:
                raise DatabaseRustPipelineInProgressError("index writer is busy")
        return read(sql, params)

    patch.setattr(db, "execute_query", read_with_busy_after)


@pytest.mark.parametrize(
    ("tool", "evidence", "notice"),
    [
        ("search", "diff", EMPTY_REALTIME_DISABLED),
        ("search", "mixed", FIRST_NOTICE),
        ("research", "diff", EMPTY_REALTIME_DISABLED),
        ("research", "mixed", FIRST_NOTICE),
        ("research", "indexed", FIRST_NOTICE),
        ("research", "none", EMPTY_REALTIME_DISABLED),
    ],
)
async def test_busy_check_distinguishes_indexed_and_historical_hits(
    project, monkeypatch, tool, evidence, notice
):
    options = {}
    if evidence in {"diff", "mixed"}:
        historical = _source(project, "historical.py")
        _commit_git_diff(project, historical)
        historical.unlink()
        options = {"commit_range": "HEAD~1..HEAD", "vector_source": "both"}

    async with _server(project) as server:
        search_service = _services(server).search_service
        search_semantic = search_service.search_semantic
        indexed = False

        async def search_after_indexing(*args, **kwargs):
            nonlocal indexed
            if not indexed:
                indexed = True
                await _seed(server, "indexed.py")
            return await search_semantic(*args, **kwargs)

        if evidence in {"mixed", "indexed"}:
            monkeypatch.setattr(search_service, "search_semantic", search_after_indexing)
        _make_second_contents_check_busy(monkeypatch, _db(server))

        if tool == "search":
            answer = await _search(server, "semantic", **options)
        else:
            answer = await _research(server, **options)

    assert answer.startswith(f"{WARNING}{notice}\n\n")
    assert answer.count(WARNING) == 1
    assert ("historical.py" in answer) == (evidence in {"diff", "mixed"})
    assert ("indexed.py" in answer) == (evidence in {"mixed", "indexed"})
    if tool == "research":
        assert (EMPTY_RESEARCH_ANSWER if evidence == "none" else ANSWER) in answer


@pytest.mark.parametrize("single_hop", [False, True])
async def test_cli_busy_contents_check_uses_the_indexed_hit(
    project, monkeypatch, capsys, single_hop
):
    async with _server(project) as server:
        await _seed(server)
    read = DuckDBProvider.execute_query
    initial = True

    def read_before_live_hit(provider, sql, params=None):
        nonlocal initial
        if "AS has_chunks" in sql:
            if not initial:
                raise DatabaseRustPipelineInProgressError("index writer is busy")
            initial = False
            return [{"has_chunks": False, "has_files": False}]
        return read(provider, sql, params)

    monkeypatch.setattr(DuckDBProvider, "execute_query", read_before_live_hit)
    capsys.readouterr()

    await _cli_search(project, regex=False, single_hop=single_hop)

    output = capsys.readouterr().out
    assert f"[WARN] {FIRST_NOTICE}" in output.splitlines()
    assert "The index is empty" not in output
    assert output.index(FIRST_NOTICE) < output.index("good.py")


@pytest.mark.parametrize("transition", ["repair", "new failure", "replace failure"])
async def test_15_semantic_search_includes_gaps_from_both_edges(project, monkeypatch, transition):
    async with _server(project) as server:
        await _seed(server)
        new = _source(project, "new.py")
        worker = _worker(server)
        if transition != "new failure":
            with monkeypatch.context() as patch:
                _live_parse_failure(patch, new)
                await _live(worker, new)

        async def change_index():
            if transition != "new failure":
                await _live(worker, new)
                await _generate_missing_vectors(server)
            if transition != "repair":
                file = _source(project, "other.py") if transition == "replace failure" else new
                with monkeypatch.context() as patch:
                    _live_parse_failure(patch, file)
                    await _live(worker, file)

        server.embedding_manager.get_provider().on_query = change_index
        answer = await _search(server, "semantic", strategy="single_hop")
        assert answer.startswith(WARNING)
        if transition == "replace failure":
            assert "2 files failed to update live" in answer
            assert "`new.py`, `other.py`" in answer
            assert answer.count(WARNING) == 1
        else:
            assert answer.startswith(f"{WARNING}{LIVE} in the index: `new.py`.")
        assert "good.py" in answer
        assert (LIVE in await _search(server)) == (transition != "repair")


@pytest.mark.parametrize("error", [DatabaseRustPipelineInProgressError, DatabaseCompactionInProgressError, DatabaseTemporarilyUnavailableError])
async def test_16_research_second_check_suppresses_only_rescan_busy_errors(project, monkeypatch, error):
    async with _server(project) as server:
        await _seed(server)
        read = _db(server).execute_query
        snapshots = 0

        def busy_after_research(sql, params=None):
            nonlocal snapshots
            if "AS has_chunks" in sql:
                snapshots += 1
            if snapshots == 2 and ("AS has_chunks" in sql or "starts_with" in sql or "modified_time IS NULL" in sql):
                raise error("database temporarily unavailable")
            return read(sql, params)

        monkeypatch.setattr(_db(server), "execute_query", busy_after_research)
        answer = await _research(server)
        assert ANSWER in answer and snapshots == 2
        assert (WARNING in answer) == (error is DatabaseTemporarilyUnavailableError)
        assert (CHECK in answer) == (error is DatabaseTemporarilyUnavailableError)


@pytest.mark.parametrize(
    "error", [DatabaseRustPipelineInProgressError, DatabaseCompactionInProgressError]
)
async def test_research_successful_followup_clears_initial_busy_notice(
    project, monkeypatch, error
):
    async with _server(project) as server:
        await _seed(server)
        await _scan(server)
        read = _db(server).execute_query
        snapshots = 0
        busy_queries = 0

        def busy_before_research(
            sql: str, params: list[Any] | None = None
        ) -> list[dict[str, Any]]:
            """Simulate a rescan blocking only the first gap check."""
            nonlocal snapshots, busy_queries
            if "AS has_chunks" in sql:
                snapshots += 1
            if snapshots == 1 and (
                "AS has_chunks" in sql
                or "starts_with" in sql
                or "modified_time IS NULL" in sql
            ):
                busy_queries += 1
                raise error("database temporarily unavailable")
            return read(sql, params)

        monkeypatch.setattr(_db(server), "execute_query", busy_before_research)

        answer = await _research(server)

        assert snapshots == 2 and busy_queries == 3
        assert ANSWER in answer and WARNING not in answer


@pytest.mark.skipif(
    os.name == "nt", reason="Windows cannot store a literal backslash in a name"
)
@pytest.mark.parametrize("origin", ["stored", "live"])
async def test_parse_failures_keep_distinct_posix_names(project, monkeypatch, origin):
    async with _server(project) as server:
        await _seed(server, "pkg/good.py")
        worker = _worker(server)
        for name in ("pkg/bad.py", r"pkg\bad.py"):
            file = _source(project, name)
            if origin == "stored":
                await _skip_row(_db(server), name, "parse_error: failed")
            else:
                with monkeypatch.context() as patch:
                    _live_parse_failure(patch, file)
                    await _live(worker, file)
        cause = (
            "are missing from the index after a parse failure"
            if origin == "stored"
            else "failed to update live and may be missing or outdated in the index"
        )

        answer = await _search(server)

        assert answer.startswith(f"{WARNING}2 files {cause}: `pkg/bad.py`, `pkg\\bad.py`.")
        assert "good.py" in answer and answer.count(WARNING) == 1


_EMPTY_FIRST_BUILD = IndexGapSnapshot(IndexGapState(started_empty=True), has_chunks=False)
_ACTIVE_FIRST_SCAN = IndexGapSnapshot(
    IndexGapState(started_empty=True, scanning=True), has_chunks=False
)
_LIVE_HITS = IndexGapSnapshot(IndexGapState(started_empty=True), has_chunks=True)
_EMPTY_AFTER_SCAN = IndexGapSnapshot(
    IndexGapState(started_empty=True, scan_succeeded=True), has_chunks=False
)
_COMPLETE = IndexGapSnapshot(
    IndexGapState(started_empty=True, scan_succeeded=True), has_chunks=True
)
_BUSY = IndexGapSnapshot(IndexGapState(), database_busy=True)
_CHECK_FAILED = IndexGapSnapshot(IndexGapState(), check_failed=True)
_UNKNOWN_STARTUP = IndexGapSnapshot(IndexGapState(started_empty=None), has_chunks=True)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(_EMPTY_FIRST_BUILD, _LIVE_HITS, [FIRST_NOTICE], id="live-hits"),
        pytest.param(_ACTIVE_FIRST_SCAN, _COMPLETE, [FIRST_NOTICE], id="scan-finishes"),
        pytest.param(_EMPTY_AFTER_SCAN, _COMPLETE, [], id="already-scanned"),
        pytest.param(
            IndexGapSnapshot(IndexGapState(started_empty=False), has_chunks=False),
            _COMPLETE,
            [FIRST_NOTICE],
            id="before-recording-startup",
        ),
        pytest.param(
            IndexGapSnapshot(
                IndexGapState(started_empty=False, scan_succeeded=True), has_chunks=False
            ),
            _COMPLETE,
            [],
            id="already-scanned-without-recording-startup",
        ),
        pytest.param(
            IndexGapSnapshot(IndexGapState(started_empty=None), has_chunks=False),
            _COMPLETE,
            [CHECK],
            id="unknown-startup-before-chunks",
        ),
        pytest.param(
            _EMPTY_FIRST_BUILD,
            _EMPTY_FIRST_BUILD,
            [EMPTY_CLI],
            id="still-empty",
        ),
        pytest.param(
            _ACTIVE_FIRST_SCAN,
            _ACTIVE_FIRST_SCAN,
            [BUILDING],
            id="still-building",
        ),
        pytest.param(
            _EMPTY_AFTER_SCAN,
            _EMPTY_AFTER_SCAN,
            [NO_CONTENT],
            id="still-no-searchable-content",
        ),
        pytest.param(
            IndexGapSnapshot(
                IndexGapState(started_empty=True, last_scan_failed=True), has_chunks=False
            ),
            _LIVE_HITS,
            [SCAN],
            id="scan-failed-before",
        ),
        pytest.param(
            _EMPTY_FIRST_BUILD,
            IndexGapSnapshot(
                IndexGapState(started_empty=True, last_scan_failed=True), has_chunks=True
            ),
            [SCAN],
            id="scan-failed-after",
        ),
        pytest.param(
            IndexGapSnapshot(
                IndexGapState(), has_chunks=True, parse_failures={"bad.py"}
            ),
            IndexGapSnapshot(
                IndexGapState(), has_chunks=True, incomplete_data={"bad.py"}
            ),
            [
                f"{PARSE}: `bad.py`.",
                f"{INCOMPLETE} and may be missing or outdated: `bad.py`.",
            ],
            id="parse-then-incomplete",
        ),
        pytest.param(
            IndexGapSnapshot(IndexGapState(), has_chunks=True, incomplete_data={"bad.py"}, live_failures={"bad.py"}),
            None, [f"{INCOMPLETE} and may be missing or outdated: `bad.py`."], id="incomplete-before-live",
        ),
        pytest.param(
            IndexGapSnapshot(
                IndexGapState(), has_chunks=True, incomplete_data={"bad.py"}
            ),
            IndexGapSnapshot(
                IndexGapState(), has_chunks=True, parse_failures={"bad.py"}
            ),
            [
                f"{PARSE}: `bad.py`.",
                f"{INCOMPLETE} and may be missing or outdated: `bad.py`.",
            ],
            id="incomplete-then-parse",
        ),
        pytest.param(
            IndexGapSnapshot(IndexGapState(), has_chunks=True, live_failures={"bad.py"}),
            IndexGapSnapshot(IndexGapState(), has_chunks=True, incomplete_data={"bad.py"}),
            [f"{INCOMPLETE} and may be missing or outdated: `bad.py`."], id="live-then-incomplete",
        ),
        pytest.param(_BUSY, _COMPLETE, [], id="busy-then-complete"),
        pytest.param(
            _BUSY,
            IndexGapSnapshot(IndexGapState(), has_chunks=True, parse_failures={"bad.py"}),
            [f"{PARSE}: `bad.py`."],
            id="busy-then-parse-failure",
        ),
        pytest.param(_BUSY, _BUSY, [CHECK], id="both-busy"),
        pytest.param(_BUSY, _CHECK_FAILED, [CHECK], id="busy-then-error"),
        pytest.param(_CHECK_FAILED, _COMPLETE, [CHECK], id="error-then-complete"),
        pytest.param(_COMPLETE, _BUSY, [], id="complete-then-busy"),
        pytest.param(
            _UNKNOWN_STARTUP, _UNKNOWN_STARTUP, [CHECK], id="unknown-startup-without-scan"
        ),
        pytest.param(_BUSY, None, [CHECK], id="single-busy-check"),
    ],
)
def test_index_gap_warnings_combines_observations(before, after, expected):
    assert index_gap_warnings(before, after) == [WARNING + text for text in expected]


@pytest.mark.parametrize(
    ("tool", "options"),
    [
        ("search", {"type": "regex"}),
        ("search", {"type": "semantic"}),
        ("code_research", {}),
    ],
    ids=["regex", "semantic", "research"],
)
async def test_unmatched_live_path_keeps_value_error_and_notices(
    project, monkeypatch, tool, options
):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
        file = _source(project, "hidden/new.py")
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, file)
            await _live(_worker(server), file)
        text = await _call(server, tool, query="alpha_marker", path="hidden", **options)
        error = json.loads(text)["error"]
        assert error["type"] == "ValueError"
        assert error["message"].startswith("path 'hidden' matches no indexed file.")
        assert f"{WARNING}{LIVE} in the index: `hidden/new.py`" in error["message"]
        assert EMBEDDING_GAP not in error["message"]


async def test_blank_filters_treat_all_paths_as_in_scope(project):
    async with _server(project) as server:
        await _seed(server)
        await _skip_row(_db(server), "bad.py", "timeout")
        expected = await _search(server)
        assert PARSE in expected
        assert await _search(server, path="") == expected
        assert await _search(server, path=" \t ") == expected


async def test_live_paths_outside_the_root_and_unreadable_paths_still_count(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        outside = _root(project).parent / "outside.py"
        outside.write_text(SOURCE, encoding="utf-8")
        unreadable = _source(project, "unreadable.py")
        worker = _worker(server)
        with monkeypatch.context() as patch:
            _live_parse_failure(patch, outside)
            _live_parse_failure(patch, unreadable)
            await _live(worker, outside)
            await _live(worker, unreadable)
        original = Path.stat

        def fail_stat(path, *args, **kwargs):
            if path == unreadable:
                raise PermissionError("unreadable file state")
            return original(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", fail_stat)
            answer = await _search(server)
        assert answer.startswith(f"{WARNING}2 files failed to update live")
        assert "outside.py`" in answer and "unreadable.py`" in answer and "good.py" in answer


async def test_missing_live_path_is_reported_only_after_file_reappears(project):
    async with _server(project) as server:
        await _seed(server)
        worker = _worker(server)
        await _live(worker, _root(project) / "new.py")
        assert WARNING not in await _search(server)
        _source(project, "new.py")
        assert LIVE in await _search(server)


@pytest.mark.parametrize("repair_during_search", [False, True])
async def test_semantic_notice_survives_search_then_clears_after_repair(
    project, repair_during_search
):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)

        async def repair() -> None:
            """Complete pending vectors while the query embedding is in flight."""
            await _generate_missing_vectors(server)

        if repair_during_search:
            server.embedding_manager.get_provider().on_query = repair

        answer = await _search(server, "semantic", strategy="single_hop")

        notice, hits = answer.split("\n\n", 1)
        assert notice == MISSING_BAD_VECTOR and "good.py" in hits
        if not repair_during_search:
            assert "bad.py" not in hits
            await repair()
        repaired = await _search(server, "semantic", strategy="single_hop")
        assert WARNING not in repaired and "bad.py" in repaired


@pytest.mark.parametrize("read_only", [False, True], ids=["realtime-off", "read-only"])
async def test_embedding_gap_notice_is_independent_of_live_indexing(project, read_only):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
    project.database.read_only = read_only
    project.mcp.realtime_indexing = read_only

    async with _server(project) as server:
        semantic = await _search(server, "semantic")
        regex = await _search(server, "regex")
        research = await _research(server)

    assert semantic.startswith(MISSING_BAD_VECTOR + "\n\n")
    assert "good.py" in semantic and "bad.py" not in semantic.split("\n\n", 1)[1]
    assert WARNING not in regex and "bad.py" in regex
    assert research.startswith(MISSING_BAD_VECTOR + "\n\n") and ANSWER in research


@pytest.mark.parametrize("mode", ["semantic", "single-hop", "regex", "research"])
async def test_cli_embedding_gap_notice_only_for_vector_queries(
    project, monkeypatch, capsys, mode
):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
    capsys.readouterr()

    if mode == "research":
        monkeypatch.setenv("CHUNKHOUND_QUICKRESEARCH_QUIET", "1")
        with _close_cli_databases():
            await research_command(
                argparse.Namespace(
                    verbose=False,
                    query="What does alpha do?",
                    path_filter=None,
                    previous_query=None,
                ),
                project,
            )
    else:
        await _cli_search(project, regex=mode == "regex", single_hop=mode == "single-hop")

    output = " ".join(capsys.readouterr().out.split())
    if mode == "regex":
        assert WARNING not in output and "[WARN]" not in output and "bad.py" in output
    else:
        hit = ANSWER if mode == "research" else "good.py"
        notice = "[WARN] " + MISSING_BAD_VECTOR.removeprefix(WARNING)
        assert WARNING not in output
        assert notice in output
        assert output.index(notice) < output.index(hit)


@pytest.mark.parametrize("tool", ["search", "code_research"])
@pytest.mark.parametrize("source", ["diff", "both"])
async def test_embedding_gap_notice_requires_indexed_vectors(project, tool, source):
    _commit_git_diff(project)
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
        opts = {"commit_range": "HEAD~1..HEAD", "vector_source": source}

        if tool == "search":
            answer = await _search(server, "semantic", **opts)
        else:
            answer = await _research(server, **opts)

    if source == "both":
        assert answer.startswith(MISSING_BAD_VECTOR + "\n\n")
        assert ("good.py" if tool == "search" else ANSWER) in answer
    else:
        assert answer == (NO_RESULTS if tool == "search" else EMPTY_RESEARCH_ANSWER)


@pytest.mark.parametrize("unusable", ["size", "model", "learned-size", "unknown-size"])
async def test_semantic_notice_checks_vectors_the_query_can_read(
    project, monkeypatch, unusable
):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
        db = _db(server)
        manager = server.embedding_manager
        provider = manager.get_provider()
        dims = 32 if unusable in {"size", "learned-size", "unknown-size"} else 16
        chunks = db.execute_query(
            "SELECT c.id FROM chunks c JOIN files f ON c.file_id = f.id "
            "WHERE f.path = 'bad.py'"
        )
        db.insert_embeddings_batch(
            [
                {
                    "chunk_id": chunk["id"],
                    "provider": provider.name,
                    "model": provider.model,
                    "embedding": [1.0] * dims,
                    "dims": dims,
                }
                for chunk in chunks
            ]
        )
        if unusable == "model":
            manager.register_provider(_Embeddings(model="query-model", dims=16))
            db.execute_query(
                "UPDATE embeddings_16 SET model = ? WHERE chunk_id NOT IN "
                "(SELECT c.id FROM chunks c JOIN files f ON c.file_id = f.id "
                "WHERE f.path = 'bad.py')",
                ["query-model"],
            )
        if unusable == "unknown-size":
            monkeypatch.setattr(type(provider), "supported_dimensions", property(lambda _: []))
        if unusable == "learned-size":
            discovered = False

            async def discover_dimensions() -> None:
                """Reveal the output size at the first query embedding."""
                nonlocal discovered
                discovered = True

            monkeypatch.setattr(
                type(provider),
                "supported_dimensions",
                property(lambda _: [16] if discovered else []),
            )
            provider.on_query = discover_dimensions

        answer = await _search(server, "semantic", strategy="single_hop")
        if unusable == "unknown-size":
            assert WARNING not in answer
            assert "good.py" in answer
            await _seed(server, "missing.py", skip_embeddings=True)
            answer = await _search(server, "semantic", strategy="single_hop")

    if unusable == "unknown-size":
        notice, hits = answer.split("\n\n", 1)
        assert notice == (
            f"{WARNING}1 chunk in 1 file has {EMBEDDING_GAP}, "
            "so it cannot find it; regex search can: `missing.py`."
        )
        assert "good.py" in hits
        return
    notice, hits = answer.split("\n\n", 1)
    assert notice == MISSING_BAD_VECTOR
    assert "good.py" in hits and "bad.py" not in hits


@pytest.mark.parametrize("ignored", ["outside-scope", "excluded", "whitespace"])
async def test_semantic_notice_ignores_chunks_outside_coverage(project, ignored):
    async with _server(project) as server:
        await _seed(server, "src/good.py")
        bad = "elsewhere/bad.py" if ignored == "outside-scope" else "src/bad.py"
        await _seed(server, bad, skip_embeddings=True)
        if ignored == "excluded":
            project.indexing.exclude = ["**/bad.py"]
        if ignored == "whitespace":
            _db(server).execute_query(
                "UPDATE chunks SET code = ? WHERE file_id = "
                "(SELECT id FROM files WHERE path = ?)",
                [" \n\t\u001c\u0085\u2003", bad],
            )

        answer = await _search(server, "semantic", path="src", strategy="single_hop")

    assert WARNING not in answer and "good.py" in answer


@pytest.mark.parametrize(("scope", "other"), [("my_pkg/sub", "myxpkg/sub"), ("my%pkg/sub", "myANYpkg/sub")])
async def test_semantic_notice_scope_treats_wildcards_literally(project, scope, other):
    async with _server(project) as server:
        await _seed(server, f"{scope}/good.py")
        await _seed(server, f"{scope}/missing.py", skip_embeddings=True)
        await _seed(server, f"{other}/outside.py", skip_embeddings=True)

        answer = await _search(server, "semantic", path=scope, strategy="single_hop")

    assert answer.startswith(
        f"{WARNING}1 chunk in 1 file has {EMBEDDING_GAP}, "
        f"so it cannot find it; regex search can: `{scope}/missing.py`.\n\n"
    )
    assert "outside.py" not in answer


@pytest.mark.parametrize(
    "scope",
    ["packages/next.js", "packages/next.js/", "next.js", "packages/next.js/missing.py"],
)
async def test_semantic_notice_scope_matches_whole_path_segments(project, scope):
    async with _server(project) as server:
        await _seed(server, "packages/next.js/good.py")
        await _seed(server, "packages/next.js/missing.py", skip_embeddings=True)
        await _seed(server, "packages/next.js.py", skip_embeddings=True)
        await _seed(server, "packages/next.jsx/outside.py", skip_embeddings=True)

        answer = await _search(server, "semantic", path=scope, strategy="single_hop")

    assert answer.startswith(
        f"{WARNING}1 chunk in 1 file has {EMBEDDING_GAP}, "
        "so it cannot find it; regex search can: `packages/next.js/missing.py`.\n\n"
    )


async def test_semantic_notice_without_coordinator_config(project, monkeypatch):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
        monkeypatch.setattr(_services(server).indexing_coordinator, "config", None)

        answer = await _search(server, "semantic")

    assert answer.startswith(MISSING_BAD_VECTOR + "\n\n") and "good.py" in answer


async def test_semantic_notice_counts_missing_files_without_an_embedding_table(project):
    async with _server(project) as server:
        for name in ("d.py", "c.py", "b.py", "a.py"):
            await _seed(server, name, skip_embeddings=True)

        answer = await _search(server, "semantic", strategy="single_hop")

    assert answer == (
        f"{WARNING}4 chunks in 4 files have {EMBEDDING_GAP}, "
        f"so it cannot find them; regex search can: `a.py`, `b.py`, `c.py`.\n\n{NO_RESULTS}"
    )


async def test_semantic_notice_counts_two_missing_chunks_in_one_file(project):
    async with _server(project) as server:
        await _seed(server, "bad.py", skip_embeddings=True)
        _db(server).execute_query(
            "INSERT INTO chunks (file_id, chunk_type, symbol, code, start_line, end_line, language) "
            "SELECT file_id, chunk_type, 'second', code, start_line, end_line, language "
            "FROM chunks WHERE file_id = (SELECT id FROM files WHERE path = 'bad.py')"
        )

        answer = await _search(server, "semantic", strategy="single_hop")

    assert answer == (
        f"{WARNING}2 chunks in 1 file have {EMBEDDING_GAP}, "
        f"so it cannot find them; regex search can: `bad.py`.\n\n{NO_RESULTS}"
    )


@pytest.mark.parametrize("missing", ["manager", "provider", "default"])
async def test_semantic_search_without_target_keeps_its_error(
    project, monkeypatch, missing
):
    async with _server(project) as server:
        await _seed(server, "bad.py", skip_embeddings=True)
        if missing == "manager":
            server.embedding_manager = None
        elif missing == "provider":
            server.embedding_manager = EmbeddingManager()
        elif missing == "default":
            def no_default() -> None:
                """Simulate a manager that cannot resolve a default provider."""
                raise ValueError("No default embedding provider set")

            monkeypatch.setattr(server.embedding_manager, "get_provider", no_default)

        error = json.loads(await _search(server, "semantic"))["error"]

    assert error["type"] == "ValueError"
    if missing == "default":
        assert error["message"] == "No default embedding provider configured."
    else:
        assert error["message"] == (
            "Semantic search requires embedding provider. "
            "Configure via .chunkhound.json or CHUNKHOUND_EMBEDDING__API_KEY. "
            "Use type='regex' for pattern-based search without embeddings."
        )


@pytest.mark.parametrize("busy", [False, True], ids=["failed-count", "second-check-busy"])
async def test_semantic_embedding_count_failure_preserves_hits_and_other_causes(
    project, monkeypatch, busy
):
    async with _server(project) as server:
        await _seed(server)
        await _seed(server, "bad.py", skip_embeddings=True)
        db = _db(server)
        db.execute_query(
            "UPDATE files SET modified_time = NULL, content_hash = NULL "
            "WHERE path = 'bad.py'"
        )
        read = db.execute_query
        counts = 0

        def fail_count(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
            """Fail the coverage SQL without blocking the query for hits."""
            nonlocal counts
            if "regexp_matches(c.code" in sql:
                counts += 1
                if not busy:
                    raise BinderException("cannot read embedding coverage")
                if counts == 2:
                    raise DatabaseRustPipelineInProgressError("rescan is writing")
            return read(sql, params)

        monkeypatch.setattr(db, "execute_query", fail_count)

        answer = await _search(server, "semantic", strategy="single_hop")

    assert f"{WARNING}{INCOMPLETE}" in answer and "good.py" in answer
    assert counts == 2
    assert (CHECK in answer) is not busy
    assert (MISSING_BAD_VECTOR in answer) is busy


async def test_semantic_notice_ignores_chunks_committed_with_first_vectors(
    project, monkeypatch
):
    async with _server(project) as server:
        db = _db(server)
        provider = server.embedding_manager.get_provider()
        read = db.execute_query
        published = False

        def publish_after_table_lookup(
            sql: str, params: list[Any] | None = None
        ) -> list[dict[str, Any]]:
            """Publish the first table and its indexed content in one transaction."""
            nonlocal published
            rows = read(sql, params)
            if published or "table_name SIMILAR TO" not in sql:
                return rows
            assert all(row["table_name"] != "embeddings_16" for row in rows)
            db.begin_transaction()
            read("CREATE SEQUENCE IF NOT EXISTS embeddings_id_seq")
            read(_create_embedding_table_sql(16))
            file_row = read(
                "INSERT INTO files (path, name, modified_time, language) "
                "VALUES ('good.py', 'good.py', CURRENT_TIMESTAMP, 'python') RETURNING id"
            )
            chunk_row = read(
                "INSERT INTO chunks (file_id, chunk_type, symbol, code, "
                "start_line, end_line, language) "
                "VALUES (?, 'function', 'alpha_marker', ?, 1, 2, 'python') RETURNING id",
                [file_row[0]["id"], SOURCE],
            )
            read(
                "INSERT INTO embeddings_16 (chunk_id, provider, model, embedding) "
                "VALUES (?, ?, ?, ?)",
                [chunk_row[0]["id"], provider.name, provider.model, [1.0] * 16],
            )
            db.commit_transaction()
            published = True
            return rows

        monkeypatch.setattr(db, "execute_query", publish_after_table_lookup)

        answer = await _search(server, "semantic", strategy="single_hop")

    assert published and "good.py" in answer
    assert EMBEDDING_GAP not in answer and CHECK not in answer


@pytest.mark.parametrize(
    ("phase_one_busy", "embedding_busy", "notices"),
    [
        pytest.param({1}, {2}, 0, id="phase-one-busy-first"),
        pytest.param({2}, {1}, 0, id="embedding-busy-first"),
        pytest.param(set(), {1, 2}, 1, id="embedding-busy-at-both-edges"),
    ],
)
async def test_semantic_busy_checks_need_evidence_for_each_cause(
    project, monkeypatch, phase_one_busy, embedding_busy, notices
):
    async with _server(project) as server:
        await _seed(server)
        db = _db(server)
        read = db.execute_query
        edge = 0

        def read_during_handover(
            sql: str, params: list[Any] | None = None
        ) -> list[dict[str, Any]]:
            """Block selected gap queries while leaving hit retrieval available."""
            nonlocal edge
            if "AS has_chunks" in sql:
                edge += 1
            if edge in phase_one_busy and (
                "AS has_chunks" in sql
                or "starts_with" in sql
                or "modified_time IS NULL" in sql
            ):
                raise DatabaseRustPipelineInProgressError("rescan is writing")
            if edge in embedding_busy and "regexp_matches(c.code" in sql:
                raise DatabaseRustPipelineInProgressError("rescan is writing")
            return read(sql, params)

        monkeypatch.setattr(db, "execute_query", read_during_handover)

        answer = await _search(server, "semantic", strategy="single_hop")

    assert "good.py" in answer
    assert answer.count(CHECK) == notices
