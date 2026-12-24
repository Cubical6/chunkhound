"""Tests for citation source rendering."""

from chunkhound.services.research.shared.citation_manager import CitationManager


def test_sources_footer_keeps_web_urls_intact() -> None:
    manager = CitationManager()
    url = "https://example.com/docs/auth?lang=en"

    footer = manager.build_sources_footer(
        chunks=[
            {
                "file_path": url,
                "start_line": 1,
                "end_line": 4,
            }
        ],
        files={url: "page content"},
        file_reference_map={url: 1},
    )

    assert f"[1] <{url}> (1 chunks: L1-4)" in footer
    assert "https:/" not in footer.replace(f"<{url}>", "")


def test_sources_footer_keeps_repository_paths_as_tree() -> None:
    footer = CitationManager().build_sources_footer(
        chunks=[
            {"file_path": "src/main.py", "start_line": 2, "end_line": 5}
        ],
        files={"src/main.py": "print('hello')"},
    )

    assert "└── src/" in footer
    assert "└── main.py (1 chunks: L2-5)" in footer


def test_final_sources_keep_fourth_range_without_changing_context() -> None:
    manager = CitationManager()
    files = {"src/a.py": "synthetic"}
    chunks = [
        {"file_path": "src/a.py", "start_line": start, "end_line": end}
        for start, end in [(80, 85), (10, 12), (30, 32), (50, 53)]
    ]
    refs = manager.build_file_reference_map(chunks, files)
    compact = manager.build_sources_footer(chunks, files, refs)
    final = manager.build_sources_footer(chunks, files, refs, show_all_ranges=True)
    assert "[1] a.py (4 chunks: L10-12, L30-32, L50-53, +1 more)" in compact
    assert "[1] a.py (4 chunks: L10-12, L30-32, L50-53, L80-85)" in final


def test_small_and_full_file_footers_are_unchanged() -> None:
    manager = CitationManager()
    files = {"a/x": "", "b/x": ""}
    for n in range(4):
        chunks = [
            {"file_path": "b/x", "start_line": i, "end_line": i}
            for i in range(1, n + 1)
        ]
        refs = manager.build_file_reference_map(chunks, files)
        compact = manager.build_sources_footer(chunks, files, refs)
        assert "[1] x (full file)" in compact and "[2] x (" in compact
        assert (
            manager.build_sources_footer(chunks, files, refs, show_all_ranges=True)
            == compact
        )
    assert manager.build_sources_footer([], {}, show_all_ranges=True) == ""


def test_final_ranges_keep_gaps_ties_duplicates_and_provenance() -> None:
    manager = CitationManager()
    url = "https://example.com/doc?x=1&v=2"
    for path in ["src/file", url]:
        chunks = [
            {"file_path": path, "start_line": a, "end_line": b}
            for a, b in [(20, 25), (1, 9), (1, 5), (4, 6), (4, 6)]
        ]
        files = {path: "do not print"}
        if path != url:
            for i, revision in enumerate(["rev2", "rev1"]):
                chunks[i].update(
                    source_provenance="transient", source_revision=revision
                )
        refs = manager.build_file_reference_map(chunks, files)
        metadata = manager.build_sources_metadata(chunks, files)
        final = manager.build_sources_footer(chunks, files, refs, show_all_ranges=True)
        assert "5 chunks: L1-9, L1-5, L4-6, L4-6, L20-25" in final
        assert "L1-9, L1-5, L4-6, +2 more" in manager.build_sources_footer(
            chunks, files, refs
        )
        assert "do not print" not in final
        if path == url:
            assert f"[1] <{url}>" in final
        else:
            assert "[1] file — current + historical: rev1, rev2" in final
        assert metadata == manager.build_sources_metadata(chunks, files)


def test_missing_bounds_do_not_hide_known_ranges() -> None:
    chunks = [
        {"file_path": "a", "end_line": 4},
        {"file_path": "a", "start_line": 9},
        {"file_path": "a"},
        {"file_path": "a", "start_line": 20, "end_line": 21},
    ]
    text = CitationManager().build_sources_footer(
        chunks, {"a": ""}, show_all_ranges=True
    )
    assert "(4 chunks: L?-4, L?-?, L9-?, L20-21)" in text
