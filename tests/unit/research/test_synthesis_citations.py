"""Protect the citation contract at the synthesis model boundary."""

import io
from types import SimpleNamespace

import pytest
from loguru import logger

from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.research import SynthesisEngine
from chunkhound.services.research.shared.citation_manager import CitationManager
from chunkhound.services.research.shared.models import ResearchContext

_ORDER_GUIDANCE = (
    "When several citations follow each other, write them in ascending order, "
    "for example {example}. Never reorder or change numbers inside code."
)
_CITATION_REQUIREMENTS = (
    "**Citations**: MANDATORY reference numbers for every claim, value, mechanism, "
    """and pattern.
   - Format: `[N]` where N is the reference number from Source References
   - Examples:
     * "timeout = 5.0s (SEARCH_TIMEOUT) [{first}]"
     * "Iterative expansion [{first}] processes results incrementally"
     * "Result dataclass [{second}] stores similarity scores"
   - Use exact values, avoid approximations like "around", "approximately", "roughly"
   - Every mechanism, value, pattern, and structural decision needs a citation
   - Use reference numbers from the Source References table provided"""
)


async def test_synthesis_prompts_use_their_own_reference_numbers(
    capturing_llm_manager, monkeypatch
):
    manager, llm = capturing_llm_manager
    citations = CitationManager()
    engine = SynthesisEngine(
        manager,
        database_services=object(),
        parent_service=SimpleNamespace(_citation_manager=citations),
    )
    files = dict.fromkeys(("a.py", "b.py", "c.py", "d.py", "e.py"), "source")
    cluster = ClusterGroup(
        cluster_id=0,
        file_paths=["e.py", "c.py", "a.py", "d.py"],
        files_content={path: files[path] for path in ("e.py", "c.py", "a.py", "d.py")},
        total_tokens=40_000,
    )
    singleton = ClusterGroup(1, ["b.py"], {"b.py": files["b.py"]}, 20_000)
    context = ResearchContext(root_query="Explain synthesis citations")
    budgets = {"output_tokens": 30_000}
    references = citations.build_file_reference_map([], files)
    monkeypatch.setattr(
        llm, "_responses", {"explain synthesis citations": "Source analysis [1]. " * 8}
    )

    await engine._single_pass_synthesis([], files, context, budgets)
    summaries = [
        await engine._map_synthesis_on_cluster(
            group,
            [],
            context,
            budgets,
            total_input_tokens=60_000,
            file_reference_map=references,
        )
        for group in (cluster, singleton)
    ]
    await engine._reduce_synthesis(summaries, [], files, context, budgets)

    single, group, one_file, reduce = llm.calls
    global_order = _ORDER_GUIDANCE.format(example="[1][3][5]")
    group_order = _ORDER_GUIDANCE.format(example="[1][4][5]")
    assert f"[4] d.py\n[5] e.py\n\n{global_order}\n\n" in single["prompt"]
    assert f"[4] d.py\n[5] e.py\n\n{global_order}\n\n" in reduce["prompt"]
    assert (
        f"[1] a.py\n[3] c.py\n[4] d.py\n[5] e.py\n\n{group_order}\n\n" in group["prompt"]
    )
    assert "[2] b.py\n\nAnalyze the following sources" in one_file["prompt"]
    assert "When several citations follow each other" not in one_file["prompt"]
    assert _CITATION_REQUIREMENTS.format(first=1, second=2) in single["system"]
    assert _CITATION_REQUIREMENTS.format(first=1, second=3) in group["system"]
    assert _CITATION_REQUIREMENTS.format(first=2, second=2) in one_file["system"]


async def test_map_warns_about_out_of_group_numbers_without_editing_summary(
    capturing_llm_manager, monkeypatch
):
    manager, llm = capturing_llm_manager
    engine = SynthesisEngine(
        manager,
        database_services=object(),
        parent_service=SimpleNamespace(_citation_manager=CitationManager()),
    )
    cluster = ClusterGroup(7, ["local.php"], {"local.php": "source"}, 20_000)
    oversized = "[" + "1" * 4301 + "]"
    summary = (
        f"Summary marker: {oversized}; `$items[0]`; "
        "possible citations [2][3][4][5][6][7][8][9][10][11][12], and valid [13]."
    )
    monkeypatch.setattr(llm, "_responses", {"check citation numbers": summary})
    messages = io.StringIO()
    sink = logger.add(messages, level="WARNING", format="{message}")

    try:
        result = await engine._map_synthesis_on_cluster(
            cluster,
            [],
            ResearchContext(root_query="Check citation numbers"),
            {"output_tokens": 30_000},
            total_input_tokens=60_000,
            file_reference_map={"local.php": 13, "other.php": 2},
        )
    finally:
        logger.remove(sink)

    assert result["summary"] == summary
    assert messages.getvalue().splitlines() == [
        "Cluster 7 has possible wrong citation numbers: [0, 2, 3, 4, 5, 6, 7, 8, 9, 10]"
    ]


async def test_map_rejects_a_file_without_a_final_reference(capturing_llm_manager):
    manager, llm = capturing_llm_manager
    engine = SynthesisEngine(
        manager,
        database_services=object(),
        parent_service=SimpleNamespace(_citation_manager=CitationManager()),
    )
    cluster = ClusterGroup(0, ["missing.php"], {"missing.php": "source"}, 20_000)

    with pytest.raises(KeyError) as error:
        await engine._map_synthesis_on_cluster(
            cluster,
            [],
            ResearchContext(root_query="Explain the source"),
            {"output_tokens": 30_000},
            total_input_tokens=60_000,
            file_reference_map={"other.php": 1},
        )

    assert error.value.args == ("missing.php",)
    assert not llm.calls
