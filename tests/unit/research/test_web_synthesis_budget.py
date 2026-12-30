"""The outgoing synthesis request must preserve web evidence selection budgets."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from chunkhound.core.git_diff.parser import parse_diff_to_chunks
from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.research import SynthesisEngine
from chunkhound.services.research.shared.citation_manager import CitationManager
from chunkhound.services.research.shared.file_reader import FileReader
from chunkhound.services.research.shared.models import ResearchContext


async def _synthesize(stage, manager, chunks, files):
    """Capture the requested synthesis stage and return its result."""
    engine = SynthesisEngine(
        manager,
        database_services=object(),
        parent_service=SimpleNamespace(_citation_manager=CitationManager()),
    )
    context = ResearchContext(root_query="Explain synthesis of the selected evidence")
    budgets = {"output_tokens": 10_000}
    if stage == "single":
        return await engine._single_pass_synthesis(chunks, files, context, budgets)

    # Clustering partitions values into fresh ordinary dictionaries. A
    # marker attached only to the original mapping would be lost here.
    cluster = ClusterGroup(
        cluster_id=0,
        file_paths=list(files),
        files_content={path: files[path] for path in files},
        total_tokens=100,
    )
    result = await engine._map_synthesis_on_cluster(
        cluster,
        chunks,
        context,
        budgets,
        total_input_tokens=100,
        file_reference_map=CitationManager().build_file_reference_map(chunks, files),
    )
    if stage == "map_reduce":
        return await engine._reduce_synthesis([result], chunks, files, context, budgets)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["single", "map"])
@pytest.mark.parametrize(
    ("byte_budget", "token_budget"),
    [(256, None), (4000, 16), (100_000, 16)],
    ids=["chunk-byte-cap", "chunk-token-cap", "full-source-token-cap"],
)
async def test_web_prompt_uses_only_budgeted_evidence(
    stage, byte_budget, token_budget, capturing_llm_manager
):
    manager, llm = capturing_llm_manager
    path = "https://example.invalid/evidence"
    selected = "SELECTED_WEB_EVIDENCE " + "x" * 1000
    excluded = "EXCLUDED_CHUNK_MUST_NOT_REACH_LLM"
    source = selected + "\n" + excluded + "\n" + "z" * 5000

    async def load_source(file_path):
        assert file_path == path
        return source

    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=byte_budget,
            get_transient_file_content_async=load_source,
        )
    )
    chunks = [
        {"file_path": path, "content": selected, "start_line": 1, "end_line": 1},
        {"file_path": path, "content": excluded, "start_line": 2, "end_line": 2},
    ]
    original_chunks = [dict(chunk) for chunk in chunks]
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=token_budget
    )
    assert sum(len(text.encode("utf-8")) for text in files.values()) <= byte_budget
    if token_budget is not None:
        assert sum(llm.estimate_tokens(text) for text in files.values()) <= token_budget

    await _synthesize(stage, manager, chunks, dict(files))

    assert len(llm.calls) == 1
    prompt = llm.calls[0]["prompt"]
    assert "SELECTED_WEB_EVIDENCE" in prompt
    assert files[path] in prompt
    assert excluded not in prompt
    assert "z" * 100 not in prompt
    assert chunks == original_chunks  # Selection must not mutate search results.


@pytest.mark.asyncio
async def test_historical_evidence_survives_unreadable_current_source(
    tmp_path, monkeypatch, capturing_llm_manager
):
    """A bad working-tree path must not discard valid historical evidence."""
    manager, _ = capturing_llm_manager
    path = "src/replaced.py"
    current_file = tmp_path / path
    current_file.parent.mkdir()
    current_file.write_text("current source", encoding="utf-8")

    def fail_read(self, *args, **kwargs):
        if self == current_file:
            raise OSError("file became unreadable")
        return original_read_text(self, *args, **kwargs)

    original_read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", fail_read)
    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=4_000,
            get_base_directory=lambda: tmp_path,
            transient_chunks_are_source=lambda chunk: bool(
                chunk.get("authoritative_source")
            ),
        )
    )
    chunks = [
        {
            "file_path": path,
            "content": "HISTORICAL_EVIDENCE",
            "start_line": 1,
            "end_line": 1,
            "authoritative_source": True,
        },
        {
            "file_path": path,
            "content": "STALE_CURRENT_SNIPPET",
            "start_line": 2,
            "end_line": 2,
        },
    ]

    files = await FileReader(services).read_files_with_budget(chunks, manager)

    assert files[path] == "HISTORICAL_EVIDENCE"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["single", "map"])
async def test_code_prompt_retains_chunk_line_markers(stage, capturing_llm_manager):
    manager, llm = capturing_llm_manager
    chunks = [
        {
            "file_path": "src/code.py",
            "content": "SELECTED_CODE_CHUNK",
            "start_line": 12,
            "end_line": 15,
        }
    ]
    await _synthesize(
        stage, manager, chunks, {"src/code.py": "UNSELECTED_FILE_CONTEXT"}
    )
    prompt = llm.calls[0]["prompt"]
    assert "# Lines 12-15\nSELECTED_CODE_CHUNK" in prompt
    assert "UNSELECTED_FILE_CONTEXT" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["single", "map_reduce"])
@pytest.mark.parametrize(
    ("token_budget", "complete_chunks"),
    [(None, 13), (650, 2)],
    ids=["character-cut", "further-token-cut"],
)
async def test_web_footer_lists_only_lines_sent_to_synthesis(
    stage, token_budget, complete_chunks, capturing_llm_manager
):
    manager, llm = capturing_llm_manager
    path = "https://example.invalid/large"
    chunks = [
        {
            "file_path": path,
            "start_line": start,
            "end_line": start + 2,
            "content": "".join(
                f"PAGE_LINE_{line:02d}".ljust(399, "x") + "\n"
                for line in range(start, start + 3)
            ),
        }
        for start in range(1, 46, 3)
    ]
    original_chunks = [dict(chunk) for chunk in chunks]
    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=64_000, transient_chunks_are_source=True
        )
    )
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=token_budget
    )
    answer = await _synthesize(stage, manager, chunks, files)

    last_line = complete_chunks * 3 + 1
    prompt = llm.calls[0]["prompt"]
    assert files[path] in prompt
    assert f"PAGE_LINE_{last_line:02d}" in prompt
    assert f"PAGE_LINE_{last_line + 1:02d}" not in prompt
    assert chunks == original_chunks
    expected_ranges = [f"L{start}-{start + 2}" for start in range(1, last_line, 3)]
    expected_ranges.append(f"L{last_line}-{last_line}")
    count = complete_chunks + 1
    assert f"**Files**: 1 | **Chunks**: {count}\n" in answer
    ranges = ", ".join(expected_ranges)
    assert answer.endswith(f"[1] <{path}> ({count} chunks: {ranges})")


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_first_chunk", [True, False])
async def test_web_footer_does_not_count_an_inserted_separator(
    keep_first_chunk, capturing_llm_manager
):
    manager, _ = capturing_llm_manager
    path = "https://example.invalid/separator"
    chunks = [
        {
            "file_path": path,
            "chunk_id": "first",
            "content": "abc\n",
            "start_line": None,
            "end_line": None,
        },
        {"file_path": path, "content": "later", "start_line": 2, "end_line": 2},
    ]
    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=64_000, transient_chunks_are_source=True
        )
    )
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=1
    )
    assert files[path] == "abc\n\n\n."
    selected = [dict(chunk) for chunk in (chunks if keep_first_chunk else chunks[1:])]
    answer = await _synthesize("single", manager, selected, files)
    if keep_first_chunk:
        assert answer.endswith(f"[1] <{path}> (1 chunks: L?-?)")
    else:
        assert "**Files**: 1 | **Chunks**: 0" in answer
        assert answer.endswith(f"[1] <{path}>")


@pytest.mark.asyncio
@pytest.mark.parametrize("token_budget", [None, 1], ids=["whole", "token-cut"])
async def test_footer_accounts_for_a_chunk_selected_after_a_whole_source_read(
    token_budget, capturing_llm_manager
):
    manager, llm = capturing_llm_manager
    path = "whole.txt"

    async def load_source(file_path):
        assert file_path == path
        return "first source line\nsecond source line\n"

    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=64_000,
            get_transient_file_content_async=load_source,
        )
    )
    chunks = [{"file_path": path, "start_line": 1, "end_line": None}]
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=token_budget
    )
    chunks.append({"file_path": path, "start_line": 2, "end_line": 2})
    answer = await _synthesize("single", manager, chunks, files)

    assert files[path] in llm.calls[0]["prompt"]
    if token_budget is None:
        assert answer.endswith("[1] whole.txt (2 chunks: L1-?, L2-2)")
    else:
        assert answer.endswith("[1] whole.txt (1 chunks: L1-?)")


@pytest.mark.asyncio
async def test_footer_tracks_expanded_current_source_at_its_actual_position(
    capturing_llm_manager,
):
    manager, llm = capturing_llm_manager
    path = "boundaries.txt"

    async def load_source(file_path):
        assert file_path == path
        return "one\ntwo\nthree\nfour\nfive\n" + "six" * 4000

    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=400,
            get_transient_file_content_async=load_source,
        )
    )
    chunks = [
        {"file_path": path, "start_line": 4, "end_line": 6, "symbol_type": "function"},
    ]
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=5
    )
    answer = await _synthesize("single", manager, chunks, files)

    assert files[path] == "one\ntwo\nthree\nfour\nfive"
    assert files[path] in llm.calls[0]["prompt"]
    assert answer.endswith("[1] boundaries.txt (1 chunks: L4-5)")


@pytest.mark.asyncio
@pytest.mark.parametrize("long_revision", ["current", "historical"])
async def test_mixed_footer_does_not_borrow_coverage_from_another_revision(
    long_revision, capturing_llm_manager
):
    manager, llm = capturing_llm_manager
    path = "shared.txt"
    historical_first = "old-first".ljust(
        150 if long_revision == "historical" else 9, "h"
    )
    current_first = "new-first".ljust(150 if long_revision == "current" else 9, "c")
    revision = "old..new"
    hunk = parse_diff_to_chunks(
        "diff --git a/shared.txt b/shared.txt\n+++ b/shared.txt\n@@ -10 +10,2 @@\n"
        "-old-deleted\n"
        f"+{historical_first}\n+old-second{'h' * 150}\n"
    )[0]

    async def load_source(file_path):
        assert file_path == path
        return "padding\n" * 9 + f"{current_first}\nnew-second{'c' * 150}\n"

    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=64_000,
            transient_chunks_are_source=lambda chunk: "source_revision" in chunk,
            get_transient_file_content_async=load_source,
        )
    )
    chunks = [
        {
            "file_path": path,
            "content": hunk.code,
            "language": hunk.language.value,
            "start_line": hunk.start_line,
            "end_line": hunk.end_line,
            "source_provenance": "transient",
            "source_revision": revision,
        },
        {"file_path": path, "start_line": 10, "end_line": 11},
    ]
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=55
    )
    answer = await _synthesize("single", manager, chunks, files)

    assert files[path] in llm.calls[0]["prompt"]
    assert ("old-second" in files[path]) == (long_revision == "current")
    assert ("new-second" in files[path]) == (long_revision == "historical")
    ranges = "L10-10, L10-11" if long_revision == "historical" else "L10-11, L10-10"
    assert answer.endswith(
        f"[1] shared.txt — current + historical: {revision} (2 chunks: {ranges})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_budget", [8, 14], ids=["diff-markup-only", "new-side-text"]
)
async def test_diff_footer_counts_only_new_side_text(
    token_budget, capturing_llm_manager
):
    manager, _ = capturing_llm_manager
    path = "change.txt"
    hunk = parse_diff_to_chunks(
        "diff --git a/change.txt b/change.txt\n+++ b/change.txt\n@@ -80,3 +80,3 @@\n"
        "-deleted line!!\n+added line\n context line\n last line\n"
    )[0]
    chunks = [
        {
            "file_path": path,
            "content": hunk.code,
            "language": hunk.language.value,
            "start_line": hunk.start_line,
            "end_line": hunk.end_line,
            "source_provenance": "transient",
            "source_revision": "old..new",
        }
    ]
    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=64_000, transient_chunks_are_source=True
        )
    )
    files = await FileReader(services).read_files_with_budget(
        chunks, manager, max_tokens=token_budget
    )
    answer = await _synthesize("single", manager, chunks, files)

    assert "-deleted line" in files[path]
    if token_budget == 8:
        assert files[path].endswith("\n+")
        assert "**Files**: 1 | **Chunks**: 0" in answer
        assert answer.endswith("[1] change.txt")
    else:
        assert "context" in files[path]
        assert "last line" not in files[path]
        assert answer.endswith(
            "[1] change.txt — historical: old..new (1 chunks: L80-81)"
        )


async def _snippet_answer(chunks, char_budget, capturing_llm_manager):
    """Return the excerpt and answer produced from selected snippets."""
    manager, llm = capturing_llm_manager
    path = chunks[0]["file_path"]
    services = SimpleNamespace(
        provider=SimpleNamespace(
            transient_source_budget_bytes=char_budget * 4,
            transient_chunks_are_source=True,
        )
    )
    files = await FileReader(services).read_files_with_budget(chunks, manager)
    answer = await _synthesize("single", manager, chunks, files)
    assert files[path] in llm.calls[0]["prompt"]
    return files[path], answer


def _parsed_diff_matches(diff):
    """Expose parser chunks with the search result's revision and provenance."""
    return [
        {
            **chunk.to_dict(),
            "chunk_id": chunk.symbol,
            "source_revision": "old..new",
            "source_provenance": "transient",
        }
        for chunk in parse_diff_to_chunks(diff)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("char_budget", [16_000, 11_000], ids=["whole", "cut-in-tail"])
async def test_diff_footer_handles_a_split_added_line(
    char_budget, capturing_llm_manager
):
    matches = _parsed_diff_matches(
        "diff --git a/added.txt b/added.txt\n+++ b/added.txt\n@@ -0,0 +1,2 @@\n"
        f"+{'a' * 12_000}\n+second line\n"
    )
    assert [(chunk["start_line"], chunk["end_line"]) for chunk in matches] == [
        (1, 1), (1, 2)
    ]
    excerpt, answer = await _snippet_answer(matches, char_budget, capturing_llm_manager)
    ranges = "L1-1, L1-2" if "second line" in excerpt else "L1-1, L1-1"
    assert ("second line" in excerpt) == (char_budget == 16_000)
    assert answer.endswith(f"[1] added.txt — historical: old..new (2 chunks: {ranges})")


@pytest.mark.asyncio
async def test_diff_footer_does_not_read_a_deleted_continuation_as_an_addition(
    capturing_llm_manager,
):
    header = "@@ -1 +1,3 @@\n"
    deleted_prefix = "a" * (10_000 - len(header) - 1)
    deleted_tail = "+" + "b" * (17_000 - len(deleted_prefix) - 1)
    matches = _parsed_diff_matches(
        "diff --git a/replaced.txt b/replaced.txt\n+++ b/replaced.txt\n"
        f"{header}-{deleted_prefix}{deleted_tail}\n+new one\n+new two\n+new three\n"
    )
    assert [(chunk["start_line"], chunk["end_line"]) for chunk in matches] == [
        (1, 1), (1, 3)
    ]
    assert matches[1]["code"].startswith("+b")
    excerpt, answer = await _snippet_answer(matches, 16_000, capturing_llm_manager)
    assert len(excerpt) == 16_000
    assert "\n+b" in excerpt and "new one" not in excerpt
    assert "**Files**: 1 | **Chunks**: 0" in answer
    assert answer.endswith("[1] replaced.txt")


@pytest.mark.asyncio
@pytest.mark.parametrize("char_budget", [16_000, 151], ids=["whole", "cut-second"])
async def test_web_footer_keeps_separate_coverage_for_identical_parent_ranges(
    char_budget, capturing_llm_manager
):
    path = "https://example.invalid/paragraph"
    lines = [f"line {i:02}\n" for i in range(1, 21)]
    chunks = [
        {
            "file_path": path,
            "chunk_id": index,
            "start_line": 1,
            "end_line": 20,
            "content": "".join(part),
        }
        for index, part in enumerate((lines[:17], lines[17:]), start=1)
    ]
    excerpt, answer = await _snippet_answer(chunks, char_budget, capturing_llm_manager)
    assert lines[17] in excerpt
    assert (lines[18] in excerpt) == (char_budget == 16_000)
    last = 20 if char_budget == 16_000 else 18
    assert answer.endswith(f"[1] <{path}> (2 chunks: L1-20, L1-{last})")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("char_budget", "last"), [(28, 4), (24, 3)], ids=["mid-line", "after-newline"]
)
async def test_web_footer_counts_a_line_only_after_its_first_character(
    char_budget, last, capturing_llm_manager
):
    path = "https://example.invalid/newline"
    text = "".join(f"line {i:02}\n" for i in range(1, 11))
    chunks = [{"file_path": path, "start_line": 1, "end_line": 10, "content": text}]
    excerpt, answer = await _snippet_answer(chunks, char_budget, capturing_llm_manager)
    assert excerpt == text[:char_budget]
    assert answer.endswith(f"[1] <{path}> (1 chunks: L1-{last})")
