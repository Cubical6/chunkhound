"""A longer final source list must not affect synthesis requests."""

from types import SimpleNamespace

import pytest

from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.research import SynthesisEngine
from chunkhound.services.research.shared.citation_manager import CitationManager
from chunkhound.services.research.shared.context_manager import ContextManager
from chunkhound.services.research.shared.models import ResearchContext


class CompactFooter(CitationManager):
    """Simulate the previous display policy with the same real synthesis."""

    def build_sources_footer(self, chunks, files, file_reference_map=None, **kwargs):
        return super().build_sources_footer(chunks, files, file_reference_map)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["single", "map_reduce"])
async def test_final_sources_only(stage, capturing_llm_manager):
    manager, llm = capturing_llm_manager
    path = "src/a.py"
    files = {path: "synthetic"}
    chunks = [
        {"file_path": path, "start_line": i, "end_line": i, "content": f"line {i}"}
        for i in range(1, 401)
    ]
    chunks.append({"file_path": "excluded", "start_line": 4, "end_line": 8})
    context = ResearchContext(root_query="Explain synthesis of the selected lines")
    budgets = {"output_tokens": 10000}

    async def synthesize(citations):
        parent = SimpleNamespace(_citation_manager=citations)
        engine = SynthesisEngine(
            manager, database_services=object(), parent_service=parent
        )
        llm.calls.clear()
        if stage == "single":
            answer = await engine._single_pass_synthesis(
                chunks, files, context, budgets
            )
        else:
            cluster = ClusterGroup(
                cluster_id=0, file_paths=[path], files_content=files, total_tokens=100
            )
            result = await engine._map_synthesis_on_cluster(
                cluster,
                chunks,
                context,
                budgets,
                total_input_tokens=100,
                file_reference_map={path: 1},
            )
            answer = await engine._reduce_synthesis(
                [result], chunks, files, context, budgets
            )
        return answer, list(llm.calls)

    old, before = await synthesize(CompactFooter())
    current, after = await synthesize(CitationManager())
    assert before == after
    assert "# Lines 400-400" in after[0]["prompt"]
    assert old.endswith("L1-1, L2-2, L3-3, +397 more)")
    assert (
        old.split("\n\n---\n\n## Sources")[0]
        == current.split("\n\n---\n\n## Sources")[0]
    )
    assert "[1] a.py (400 chunks: L1-1, L2-2, L3-3, L4-4," in current
    all_ranges = ", ".join(f"L{i}-{i}" for i in range(1, 401))
    assert current.endswith(f"[1] a.py (400 chunks: {all_ranges})")
    assert "excluded" not in current.split("## Sources")[-1]
    service = SimpleNamespace(_citation_manager=CitationManager())
    gist = ContextManager(service).build_exploration_gist({"chunks": chunks[:-1]})
    assert gist.endswith("L1-1, L2-2, L3-3, +397 more)")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["single", "map_reduce"])
async def test_final_sources_show_unknown_bounds(stage, capturing_llm_manager):
    manager, _ = capturing_llm_manager
    path = "src/unknown.py"
    files = {path: "source"}
    chunks = [
        {"file_path": path, "start_line": 80, "end_line": None, "content": "open end"},
        {
            "file_path": path,
            "start_line": None,
            "end_line": 12,
            "content": "open start",
        },
        {"file_path": path, "start_line": None, "end_line": None, "content": "unknown"},
    ]
    context = ResearchContext(root_query="Explain synthesis of the selected lines")
    budgets = {"output_tokens": 10000}
    engine = SynthesisEngine(
        manager,
        database_services=object(),
        parent_service=SimpleNamespace(_citation_manager=CitationManager()),
    )
    if stage == "single":
        answer = await engine._single_pass_synthesis(chunks, files, context, budgets)
    else:
        cluster = ClusterGroup(
            cluster_id=0, file_paths=[path], files_content=files, total_tokens=100
        )
        result = await engine._map_synthesis_on_cluster(
            cluster,
            chunks,
            context,
            budgets,
            total_input_tokens=100,
            file_reference_map={path: 1},
        )
        answer = await engine._reduce_synthesis(
            [result], chunks, files, context, budgets
        )
    assert answer.endswith("[1] unknown.py (3 chunks: L?-12, L?-?, L80-?)")
