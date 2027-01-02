"""Exercise revision drift through the real index, research pipeline, and MCP tools."""

import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest

from chunkhound.core import decision_log
from chunkhound.core.config.config import Config
from chunkhound.database_factory import DatabaseServices, create_services
from chunkhound.embeddings import EmbeddingManager
from chunkhound.interfaces.embedding_provider import RerankResult
from chunkhound.interfaces.llm_provider import LLMResponse, OutputLimitIntent
from chunkhound.llm_manager import LLMManager
from chunkhound.mcp_server.tools import deep_research_impl, search_impl
from chunkhound.services.research.shared.file_reader import FileReader
from chunkhound.utils.hashing import compute_file_hash
from tests.fixtures.fake_providers import ConstantEmbeddingProvider, FakeLLMProvider

QUERY = "How does the alpha function work?"
STORED = "def alpha():\n    return 'STORED_MARKER'\n"
EDITED = STORED.replace("STORED_MARKER", "EDITED_MARKER")
FACT = "Extract atomic facts from this source material:"
SINGLE = "Expert researcher synthesizing complete analysis."
MAP = "You are analyzing a subset of sources"
REDUCE = "You have been provided with analyses of different code clusters."


class ResearchEmbeddings(ConstantEmbeddingProvider):
    """Keep every candidate equally relevant so selection cannot hide drift."""

    base_url: str | None = None

    async def rerank(
        self, query: str, documents: list[str], top_k: int | None = None
    ) -> list[RerankResult]:
        """Assign a uniform relevance score to every returned candidate."""
        count = len(documents) if top_k is None else min(top_k, len(documents))
        return [RerankResult(index=i, score=1.0) for i in range(count)]


class CapturingLLM(FakeLLMProvider):
    """Capture all system and user prompts without requiring an external model."""

    def __init__(self) -> None:
        super().__init__(responses={"unused": "{}"})
        self.prompts: list[tuple[str, str]] = []

    def estimate_tokens(self, text: str) -> int:
        """Exercise large-source and clustering budgets with compact excerpts."""
        if "LARGE_MOVED_SOURCE" in text:
            return 50_001
        if text.startswith("def map_input_"):
            return 3_500
        return super().estimate_tokens(text)

    async def complete(
        self,
        prompt: str,
        system: str | None = None,
        max_completion_tokens: int | OutputLimitIntent = 4096,
        timeout: int | None = None,
    ) -> LLMResponse:
        """Return empty facts or an analysis grounded in the supplied test input."""
        self.prompts.append((system or "", prompt))
        if FACT in prompt:
            response = "[]"
        else:
            response = "The alpha function returns a value to its caller. " * 24
            if system and system.startswith(MAP) and "STORED_MARKER" in prompt:
                response += "The indexed implementation returns STORED_MARKER."
        return LLMResponse(
            content=response, tokens_used=100, model=self.model, finish_reason="stop"
        )

    async def complete_structured(
        self,
        prompt: str,
        json_schema: dict[str, Any],
        system: str | None = None,
        max_completion_tokens: int | OutputLimitIntent = 4096,
    ) -> dict[str, Any]:
        """Keep exploration on the real search results without inventing queries."""
        self.prompts.append((system or "", prompt))
        return {"questions": [], "gaps": []}

    def matching(self, fragment: str) -> str:
        """Return user prompts for a stage identified by its system or user text."""
        matches = [
            prompt
            for system, prompt in self.prompts
            if fragment in system or fragment in prompt
        ]
        assert matches, f"No prompt for {fragment!r}"
        return "\n".join(matches)


@dataclass
class ResearchProject:
    """An isolated project backed by an actual DuckDB index."""

    root: Path
    config: Config
    services: DatabaseServices
    embeddings: EmbeddingManager
    llm: LLMManager
    capture: CapturingLLM

    async def index(self) -> None:
        """Index source files and make them available to semantic research."""
        coordinator = self.services.indexing_coordinator
        indexed = await coordinator.process_directory(
            self.root, patterns=["**/*.py"], exclude_patterns=[]
        )
        assert indexed["status"] == "success", indexed
        embedded = await coordinator.generate_missing_embeddings()
        assert embedded["generated"] > 0, embedded

    async def research(self, **options: Any) -> dict[str, Any]:
        """Run the MCP implementation and retain only this invocation's prompts."""
        self.capture.prompts.clear()
        return await deep_research_impl(
            self.services,
            self.embeddings,
            self.llm,
            QUERY,
            config=self.config,
            **options,
        )


@pytest.fixture
def project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ResearchProject]:
    """Open a local index and substitute only the external model providers."""
    root = (tmp_path / "project").resolve()
    root.mkdir()
    db_path = root / ".chunkhound" / "db"
    db_path.parent.mkdir()
    config = Config(
        target_dir=root,
        database={"path": db_path, "provider": "duckdb"},
        indexing={"include": ["*.py"], "exclude": []},
        research={"algorithm": "v3", "query_expansion_enabled": False},
    )
    embeddings = EmbeddingManager()
    embeddings.register_provider(ResearchEmbeddings(dims=16), set_default=True)
    capture = CapturingLLM()
    monkeypatch.setattr(LLMManager, "_create_provider", lambda self, config: capture)
    role = {"provider": "fake", "model": "fake-gpt"}
    llm = LLMManager(role, dict(role))
    services = create_services(db_path, config, embeddings)
    services.provider.connect()
    try:
        yield ResearchProject(root, config, services, embeddings, llm, capture)
    finally:
        services.provider.disconnect()


def assert_notice(
    result: dict[str, Any],
    name: str,
    status: str,
    detail: str,
    *,
    expected_gap_notice: str | None = None,
) -> None:
    """Require the same warning both before the answer and in result metadata."""
    warnings = result["metadata"]["warnings"]
    matching = [
        warning for warning in warnings if name in warning and status in warning
    ]
    assert len(matching) == 1, warnings
    warning = matching[0]
    assert detail in warning
    blocks = result["answer"].split("\n\n")
    if expected_gap_notice is not None:
        assert blocks.pop(0) == expected_gap_notice
    notes = blocks[: len(warnings)]
    assert all(note.startswith("> **Note:** ") for note in notes)
    assert f"> **Note:** {warning}" in notes


def assert_no_notice(result: dict[str, Any]) -> None:
    """Require an unchanged answer surface and no warning metadata."""
    assert not result["answer"].startswith("> **Note:**")
    assert "warnings" not in result["metadata"]


def assert_indexed_prompts(
    capture: CapturingLLM, *, absent: str = "EDITED_MARKER", synthesis: str = SINGLE
) -> None:
    """Require indexed evidence in both stages and exclude the newer marker."""
    assert "STORED_MARKER" in capture.matching(FACT)
    assert "STORED_MARKER" in capture.matching(synthesis)
    assert all(absent not in user for _, user in capture.prompts)


@pytest.mark.parametrize("algorithm", ["v1", "v2", "v3"])
async def test_small_edit_uses_indexed_prompts_and_visible_notice(
    project: ResearchProject, algorithm: Literal["v1", "v2", "v3"]
) -> None:
    project.config.research.algorithm = algorithm
    file = project.root / "alpha.py"
    file.write_text(STORED, encoding="utf-8")
    await project.index()
    file.write_text(EDITED, encoding="utf-8")

    result = await project.research()

    assert_indexed_prompts(project.capture)
    assert_notice(
        result, file.name, "changed since indexing", "line numbers use indexed"
    )
    assert "# Lines 1-2\ndef alpha():" in project.capture.matching(SINGLE)


async def test_reindex_between_search_and_read_keeps_hit_revision(
    project: ResearchProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = project.root / "alpha.py"
    file.write_text(STORED, encoding="utf-8")
    await project.index()
    read = FileReader.read_files_with_budget

    async def reindex_before_read(
        reader: FileReader,
        chunks: list[dict[str, Any]],
        llm_manager: LLMManager,
        max_tokens: int | None = None,
    ) -> dict[str, str]:
        """Replace and reindex the file after discovery hands off its real hits."""
        assert any("STORED_MARKER" in chunk.get("content", "") for chunk in chunks)
        file.write_text(EDITED, encoding="utf-8")
        indexed = await project.services.indexing_coordinator.process_file(
            file, skip_embeddings=True
        )
        assert indexed["status"] == "success", indexed
        (row,) = project.services.provider.execute_query(
            "SELECT content_hash FROM files WHERE path = ?", [file.name]
        )
        assert row["content_hash"] == compute_file_hash(file)
        return await read(reader, chunks, llm_manager, max_tokens)

    monkeypatch.setattr(FileReader, "read_files_with_budget", reindex_before_read)

    result = await project.research()

    assert_indexed_prompts(project.capture)
    assert_notice(
        result, file.name, "changed since indexing", "indexed text",
        expected_gap_notice=(
            "> **Warning:** 1 chunk in 1 file has no embedding that semantic search "
            "can use, so it cannot find it; regex search can: `alpha.py`."
        ),
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "moved-large-function",
        "edit-outside-function",
        "same-size-and-mtime",
        "deleted-with-other-file",
        "deleted-only-file",
        "replaced-by-directory",
    ],
)
async def test_drift_keeps_indexed_evidence(
    project: ResearchProject, scenario: str
) -> None:
    file = project.root / "alpha.py"
    stored, edited = STORED, EDITED
    absent = "EDITED_MARKER"
    if scenario == "moved-large-function":
        stored = "\n" * 18_000 + STORED.replace(
            "STORED_MARKER", "STORED_MARKER LARGE_MOVED_SOURCE"
        )
        absent = "SHIFTED_DISK"
        edited = "# SHIFTED_DISK puts the function below its indexed lines\n" * 4_000
        edited += stored
    elif scenario == "edit-outside-function":
        edited = stored + "\nprint('EDITED_MARKER')\n"
    elif scenario == "deleted-with-other-file":
        (project.root / "other.py").write_text(
            "def other():\n    return 'OTHER_MARKER'\n", encoding="utf-8"
        )
    file.write_text(stored, encoding="utf-8")
    await project.index()

    unreadable = scenario.startswith("deleted") or scenario == "replaced-by-directory"
    if unreadable:
        file.unlink()
        if scenario == "replaced-by-directory":
            file.mkdir()
    else:
        before = file.stat()
        file.write_text(edited, encoding="utf-8")
        if scenario == "same-size-and-mtime":
            os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = file.stat()
            assert (after.st_size, after.st_mtime_ns) == (
                before.st_size,
                before.st_mtime_ns,
            )

    result = await project.research()

    assert_indexed_prompts(project.capture, absent=absent)
    status = "no longer readable on disk" if unreadable else "changed since indexing"
    assert_notice(result, file.name, status, "indexed text")
    if scenario == "deleted-with-other-file":
        assert "OTHER_MARKER" in project.capture.matching(FACT)
        assert "OTHER_MARKER" in project.capture.matching(SINGLE)


async def test_map_reduce_keeps_indexed_evidence_and_visible_notice(
    project: ResearchProject,
) -> None:
    file = project.root / "alpha.py"
    file.write_text(STORED, encoding="utf-8")
    for i in range(16):
        (project.root / f"input_{i}.py").write_text(
            f"def map_input_{i}():\n    return 'unique input {i}'\n", encoding="utf-8"
        )
    await project.index()
    file.write_text(EDITED, encoding="utf-8")

    result = await project.research()

    assert_indexed_prompts(project.capture, synthesis=MAP)
    assert "STORED_MARKER" in project.capture.matching(REDUCE)
    assert_notice(result, file.name, "changed since indexing", "indexed text")


async def test_unchanged_files_keep_live_decoding_and_context(
    project: ResearchProject,
) -> None:
    expected: dict[str, str] = {}
    fixtures = {
        "utf8": ("utf-8", "\n"),
        "latin1": ("latin-1", "\n"),
        "crlf": ("utf-8", "\r\n"),
    }
    outside_hit = "\n\n  \t\n\n"
    for name, (encoding, newline) in fixtures.items():
        path = project.root / f"{name}.py"
        source = f"def {name}():\n    return 'café {name}'" + outside_hit
        path.write_bytes(source.replace("\n", newline).encode(encoding))
        expected[path.name] = path.read_text(encoding="utf-8", errors="ignore")
    await project.index()
    rows = project.services.provider.execute_query("SELECT code FROM chunks")
    assert rows and all(outside_hit not in row["code"] for row in rows)

    result = await project.research()

    assert_no_notice(result)
    facts = project.capture.matching(FACT)
    for file, text in expected.items():
        assert f"### {file}\n```\n{text}\n```" in facts


def git(root: Path, *args: str) -> None:
    """Build local history without invoking developer hooks or signing tools."""
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Research Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            *args,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        timeout=30,
    )


async def test_diff_both_keeps_live_text_and_names_changed_and_deleted_files(
    project: ResearchProject,
) -> None:
    file = project.root / "alpha.py"
    gone = project.root / "gone.py"
    file.write_text(STORED, encoding="utf-8")
    gone.write_text("def gone():\n    return 'DELETED_MARKER'\n", encoding="utf-8")
    git(project.root, "init", "-q")
    git(project.root, "add", "alpha.py", "gone.py")
    git(project.root, "commit", "-qm", "Baseline")
    await project.index()
    history = project.root / "history.py"
    history.write_text(
        "def history():\n    return 'HISTORY_MARKER'\n", encoding="utf-8"
    )
    git(project.root, "add", "history.py")
    git(project.root, "commit", "-qm", "Historical evidence")
    history.unlink()
    file.write_text(EDITED, encoding="utf-8")
    gone.unlink()

    result = await project.research(commit_range="HEAD~1..HEAD", vector_source="both")

    for stage in (FACT, SINGLE):
        prompt = project.capture.matching(stage)
        assert "EDITED_MARKER" in prompt and "HISTORY_MARKER" in prompt
        assert "STORED_MARKER" not in prompt and "DELETED_MARKER" not in prompt
    assert_notice(result, file.name, "changed since indexing", "may use current text")
    assert_notice(result, gone.name, "no longer readable on disk", "not available")
    warnings = result["metadata"]["warnings"]
    assert all(history.name not in warning for warning in warnings)


async def test_diff_both_warns_when_only_historical_excerpt_survives(
    project: ResearchProject,
) -> None:
    name = "pkg/__init__.py"
    file = project.root / name
    file.parent.mkdir()
    padding = "\n" * 40
    file.write_text(padding + STORED, encoding="utf-8")
    git(project.root, "init", "-q")
    git(project.root, "add", name)
    git(project.root, "commit", "-qm", "Baseline")
    await project.index()

    history = "def history():\n    return 'HISTORY_MARKER'\n"
    file.write_text(history + padding + STORED, encoding="utf-8")
    git(project.root, "add", name)
    git(project.root, "commit", "-qm", "Historical evidence above indexed function")
    file.write_text("print('CURRENT_ONLY_MARKER')", encoding="utf-8")

    result = await project.research(commit_range="HEAD~1..HEAD", vector_source="both")

    for stage in (FACT, SINGLE):
        prompt = project.capture.matching(stage)
        assert "HISTORY_MARKER" in prompt
        assert "CURRENT_ONLY_MARKER" not in prompt
        assert "STORED_MARKER" not in prompt
        assert "[Current working-tree evidence]" not in prompt
    assert_notice(
        result,
        f"`{name}`",
        "changed since indexing",
        "may use current text where a matching excerpt is available",
    )


async def test_notice_does_not_leak_into_next_run_with_decision_log(
    project: ResearchProject,
) -> None:
    file = project.root / "alpha.py"
    file.write_text(STORED, encoding="utf-8")
    await project.index()
    file.write_text(EDITED, encoding="utf-8")
    project.config.decision_log.enabled = True
    decision_log.configure(project.config, project.root)
    try:
        assert decision_log.is_enabled()
        first = await project.research()
        assert_notice(first, file.name, "changed since indexing", "indexed text")
        file.write_text(STORED, encoding="utf-8")
        second = await project.research()
    finally:
        project.config.decision_log.enabled = False
        decision_log.configure(project.config, project.root)

    assert_no_notice(second)


@pytest.mark.parametrize("search_type", ["semantic", "regex"])
async def test_search_does_not_expose_index_hash(
    project: ResearchProject, search_type: Literal["semantic", "regex"]
) -> None:
    (project.root / "alpha.py").write_text(STORED, encoding="utf-8")
    await project.index()

    result = await search_impl(
        project.services,
        project.embeddings,
        search_type,
        "STORED_MARKER",
        strategy="single_hop",
    )

    assert result["results"]
    assert all("content_hash" not in hit for hit in result["results"])


@pytest.mark.parametrize("unknown_hash", ["", None], ids=["empty", "null"])
@pytest.mark.parametrize("missing", [False, True], ids=["live", "missing"])
async def test_unknown_hash_uses_live_text_unless_file_is_missing(
    project: ResearchProject, unknown_hash: str | None, missing: bool
) -> None:
    file = project.root / "alpha.py"
    file.write_text(STORED, encoding="utf-8")
    await project.index()
    project.services.provider.execute_query(
        "UPDATE files SET content_hash = ? WHERE path = ?", [unknown_hash, file.name]
    )
    if missing:
        file.unlink()
    else:
        file.write_text(EDITED, encoding="utf-8")

    result = await project.research()

    if missing:
        assert_indexed_prompts(project.capture)
        assert_notice(result, file.name, "no longer readable on disk", "indexed text")
    else:
        assert_no_notice(result)
        assert "EDITED_MARKER" in project.capture.matching(FACT)
        assert "STORED_MARKER" in project.capture.matching(SINGLE)


async def test_missing_file_without_stored_text_is_skipped(
    project: ResearchProject,
) -> None:
    gone = project.root / "gone.py"
    gone.write_text(STORED, encoding="utf-8")
    (project.root / "other.py").write_text(
        "def other():\n    return 'OTHER_MARKER'\n", encoding="utf-8"
    )
    await project.index()
    project.services.provider.execute_query(
        "UPDATE chunks SET code = '' "
        "WHERE file_id = (SELECT id FROM files WHERE path = ?)",
        [gone.name],
    )
    gone.unlink()

    result = await project.research()

    assert "OTHER_MARKER" in project.capture.matching(FACT)
    assert "### gone.py" not in project.capture.matching(FACT)
    assert "gone.py" not in result["metadata"]["sources"]["files"]
