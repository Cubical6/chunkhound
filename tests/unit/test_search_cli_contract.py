"""In-process contract tests for search functionality.

Replaces the flaky subprocess-based TestSearchCLI in tests/test_search_cli.py.
Uses real DuckDB and tree-sitter parsing, with fake providers for network calls.
"""

import asyncio

import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.config.database_config import DatabaseConfig
from chunkhound.core.config.indexing_config import IndexingConfig
from chunkhound.core.config.research_config import ResearchConfig
from chunkhound.database_factory import create_services
from chunkhound.embeddings import EmbeddingManager
from chunkhound.llm_manager import LLMManager
from chunkhound.mcp_server.tools import deep_research_impl, execute_tool, search_impl
from chunkhound.services.directory_indexing_service import DirectoryIndexingService
from tests.fixtures.fake_providers import ConstantEmbeddingProvider, FakeLLMProvider

# --- Shared test project content (matches old TestSearchCLI fixture) ---

CALCULATOR_PY = '''
def calculate_tax(income, rate):
    """Calculate tax based on income and rate."""
    if income <= 0:
        return 0
    return income * rate

class TaxCalculator:
    def __init__(self, default_rate=0.25):
        self.default_rate = default_rate

    def compute_annual_tax(self, salary):
        return calculate_tax(salary, self.default_rate)
'''

STRING_UTILS_PY = '''
def format_number(num):
    """Format a number for display."""
    return f"Number: {num}"

def validate_email(email):
    """Basic email validation."""
    return "@" in email and "." in email

def process_text(text):
    """Process text by trimming and lowercasing."""
    return text.strip().lower()
'''

MAIN_PY = '''
from calculator import TaxCalculator

def main():
    """Main application entry point."""
    calc = TaxCalculator()
    result = calc.compute_annual_tax(50000)
    print(f"Annual tax: {result}")

if __name__ == "__main__":
    main()
'''


@pytest.fixture
def fake_embeddings() -> EmbeddingManager:
    """Supply deterministic embeddings without network calls."""
    manager = EmbeddingManager()
    manager.register_provider(ConstantEmbeddingProvider(), set_default=True)
    return manager


@pytest.fixture
def fake_llm(monkeypatch) -> LLMManager:
    """Supply deterministic completions without network calls."""
    monkeypatch.setattr(LLMManager, "_create_provider", lambda *_: FakeLLMProvider())
    return LLMManager({"provider": "fake"}, {"provider": "fake"})


@pytest.fixture
def non_git_cwd(tmp_path, monkeypatch):
    """Keep repository discovery inside the temporary project."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))


@pytest.fixture
def forbid_git(non_git_cwd, monkeypatch):
    """Fail if an indexed-only request reaches the Git subprocess boundary."""

    async def fail_git(*args, **kwargs):
        pytest.fail("Indexed-only requests must not invoke Git")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_git)


@pytest.fixture
async def indexed_project(tmp_path, request):
    """Index a temporary project, optionally including searchable embeddings."""
    (tmp_path / "calculator.py").write_text(CALCULATOR_PY)
    utils_dir = tmp_path / "utils"
    utils_dir.mkdir()
    (utils_dir / "string_utils.py").write_text(STRING_UTILS_PY)
    (tmp_path / "main.py").write_text(MAIN_PY)

    db_file = tmp_path / "search.duckdb"
    config = Config(
        database=DatabaseConfig(path=db_file, provider="duckdb"),
        indexing=IndexingConfig(include=["*.py"]),
        target_dir=tmp_path,
    )
    if getattr(request, "param", False):
        services = create_services(
            db_file, config, request.getfixturevalue("fake_embeddings")
        )
        result = await services.indexing_coordinator.process_file(
            tmp_path / "calculator.py"
        )
        assert result["status"] == "success"
        assert not result.get("embedding_error")
    else:
        services = create_services(db_file, config)
        indexing_service = DirectoryIndexingService(
            indexing_coordinator=services.indexing_coordinator,
            config=config,
        )
        await indexing_service.process_directory(tmp_path, no_embeddings=True)

    yield tmp_path, services


async def _regex_search(services, query, **kwargs):
    return await search_impl(
        services=services,
        embedding_manager=None,
        type="regex",
        query=query,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_regex_finds_function(indexed_project):
    tmp_path, services = indexed_project
    resp = await _regex_search(services, "calculate_tax")
    results = resp["results"]
    assert len(results) >= 1
    matched = [r for r in results if "calculate_tax" in r.get("content", "")]
    assert len(matched) >= 1
    file_paths = " ".join(r.get("file_path", "") for r in matched)
    assert "calculator.py" in file_paths


@pytest.mark.asyncio
async def test_path_filter_scopes_results(indexed_project):
    tmp_path, services = indexed_project
    resp = await _regex_search(services, "def", path="utils/")
    results = resp["results"]
    assert len(results) >= 1
    for r in results:
        assert "utils" in r.get("file_path", "")


@pytest.mark.asyncio
async def test_pagination_page_size(indexed_project):
    tmp_path, services = indexed_project
    resp = await _regex_search(services, "def", page_size=1)
    assert len(resp["results"]) == 1
    pagination = resp["pagination"]
    assert pagination["has_more"] is True or pagination.get("total", 0) > 1


@pytest.mark.asyncio
async def test_pagination_offset_different_results(indexed_project):
    tmp_path, services = indexed_project
    resp0 = await _regex_search(services, "def", page_size=1, offset=0)
    resp1 = await _regex_search(services, "def", page_size=1, offset=1)
    r0 = resp0["results"][0]
    r1 = resp1["results"][0]
    assert r0.get("content") != r1.get("content") or r0.get("start_line") != r1.get(
        "start_line"
    )


@pytest.mark.asyncio
async def test_regex_empty_results(indexed_project):
    tmp_path, services = indexed_project
    resp = await _regex_search(services, "nonexistent_xyz_abc")
    assert resp["results"] == []


@pytest.mark.asyncio
async def test_result_structure(indexed_project):
    tmp_path, services = indexed_project
    resp = await _regex_search(services, "def")
    assert len(resp["results"]) >= 1
    required_keys = {"file_path", "content", "start_line", "end_line"}
    for r in resp["results"]:
        assert required_keys.issubset(r.keys()), (
            f"Missing keys: {required_keys - r.keys()}"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "commit_arg",
    [
        {"commit_range": "HEAD~1..HEAD"},
        {"commit_hash": "HEAD"},
        {"last_n_commits": 3},
    ],
)
async def test_mcp_regex_warns_that_commit_inputs_are_ignored(
    indexed_project, commit_arg, forbid_git
):
    tmp_path, services = indexed_project
    md = await execute_tool(
        tool_name="search",
        services=services,
        embedding_manager=None,
        arguments={"type": "regex", "query": "calculate_tax", **commit_arg},
    )
    assert isinstance(md, str)
    (param,) = commit_arg
    assert md.startswith("> **Warning:**"), md[:300]
    assert f"ignores git diff params ({param})" in md
    assert "calculator.py" in md


@pytest.mark.parametrize("indexed_project", [True], indirect=True)
async def test_mcp_semantic_db_ignores_last_n_commits(
    indexed_project, fake_embeddings, forbid_git
):
    _, services = indexed_project

    response = await search_impl(
        services,
        fake_embeddings,
        "semantic",
        "calculate_tax",
        strategy="single_hop",
        vector_source="db",
        last_n_commits=3,
    )

    assert any("calculate_tax" in row["content"] for row in response["results"])


@pytest.mark.parametrize("indexed_project", [True], indirect=True)
async def test_mcp_research_db_ignores_last_n_commits(
    indexed_project, fake_embeddings, fake_llm, forbid_git
):
    project_dir, services = indexed_project

    response = await deep_research_impl(
        services,
        fake_embeddings,
        fake_llm,
        "How does calculate_tax work?",
        config=Config(target_dir=project_dir, research=ResearchConfig(algorithm="v1")),
        vector_source="db",
        last_n_commits=3,
    )

    assert response["answer"]
    assert response["metadata"]["chunks_analyzed"] > 0


@pytest.mark.parametrize(
    ("tool_name", "mode"),
    [
        ("search", {"type": "regex"}),
        ("search", {"type": "semantic", "vector_source": "db"}),
        ("code_research", {"vector_source": "db"}),
    ],
    ids=["regex", "semantic-db", "research-db"],
)
@pytest.mark.parametrize(
    ("selectors", "error"),
    [
        ({"last_n_commits": 0}, "last_n_commits must be a positive integer"),
        ({"last_n_commits": 3, "commit_hash": "HEAD"}, "Provide at most one"),
        ({"commit_hash": " "}, "commit_hash must not be empty"),
    ],
    ids=["nonpositive", "mutually-exclusive", "blank-hash"],
)
async def test_mcp_indexed_only_modes_still_validate_commit_selectors(
    indexed_project,
    fake_embeddings,
    fake_llm,
    forbid_git,
    tool_name,
    mode,
    selectors,
    error,
):
    _, services = indexed_project
    with pytest.raises(ValueError, match=error):
        await execute_tool(
            tool_name=tool_name,
            services=services,
            embedding_manager=fake_embeddings,
            llm_manager=fake_llm,
            arguments={"query": "calculate_tax", **mode, **selectors},
        )


async def test_mcp_semantic_diff_requires_git_for_last_n_commits(
    indexed_project, fake_embeddings, non_git_cwd
):
    _, services = indexed_project
    with pytest.raises(ValueError, match="last_n_commits could not read"):
        await search_impl(
            services,
            fake_embeddings,
            "semantic",
            "calculate_tax",
            vector_source="diff",
            last_n_commits=3,
        )
