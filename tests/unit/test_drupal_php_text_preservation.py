"""Parse and storage contracts for text alongside Drupal PHP chunks."""

from pathlib import Path

import duckdb
import pytest

from chunkhound import pipeline_bridge
from chunkhound.core.config.config import Config
from chunkhound.core.types.common import FileId, Language
from chunkhound.parsers.parser_factory import create_parser_for_language
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.indexing_coordinator import IndexingCoordinator

_FUNCTION = "function render_footer($title) {\n  return strtoupper($title);\n}"
_FOOTER = "<p>The archive footer lists searchable notes from the previous release.</p>"
_MIXED_FILE = f"<?php\n\n{_FUNCTION}\n\n?>\n\n{_FOOTER}\n"
_ROUTES = ["callback", "direct", "timeout-child"]


def _parse_via_route(
    path: Path, route: str, *, index_unknown_files: bool
) -> tuple[str, list[dict], str | None, str | None]:
    """Return a common result shape while exercising each real entry point."""
    if route == "callback":
        language, chunks, skip = pipeline_bridge.parse_file_callback(
            str(path), index_unknown_files=index_unknown_files
        )
        return language, chunks, None, skip

    cfg = pipeline_bridge._ParsePoolConfig(
        index_unknown_files=index_unknown_files,
        per_file_timeout_secs=20 if route == "timeout-child" else 0,
        per_file_timeout_min_size_kb=0,
    )
    return pipeline_bridge._parse_one_file((str(path), cfg))


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize("index_unknown_files", [False, True])
def test_drupal_mixed_file_has_the_same_chunks_via_each_route(
    tmp_path: Path, route: str, index_unknown_files: bool
) -> None:
    path = tmp_path / "demo.INC"
    path.write_text(_MIXED_FILE, encoding="utf-8")
    language, php_chunks, skip = pipeline_bridge.parse_file_callback(str(path))
    assert (language, skip) == ("php", None)
    assert any(chunk["symbol"] == "render_footer" for chunk in php_chunks)
    assert {chunk["language"] for chunk in php_chunks} == {"php"}
    expected_chunks = php_chunks
    if index_unknown_files:
        start_byte = _MIXED_FILE.encode().index(_FOOTER.encode())
        end_byte = start_byte + len(_FOOTER.encode())
        expected_chunks = [
            *php_chunks,
            {
                "symbol": "paragraph_9",
                "start_line": 9,
                "end_line": 9,
                "code": _FOOTER,
                "chunk_type": "paragraph",
                "file_id": 0,
                "file_path": str(path),
                "language": "text",
                "start_byte": start_byte,
                "end_byte": end_byte,
            },
        ]

    result = _parse_via_route(path, route, index_unknown_files=index_unknown_files)

    assert result == ("php", expected_chunks, None, None)


@pytest.mark.parametrize("change", ["replace", "delete"])
def test_drupal_callback_keeps_one_version_after_source_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    path = tmp_path / "demo.inc"
    path.write_text(_MIXED_FILE, encoding="utf-8")
    replacement = tmp_path / "replacement.inc"
    replacement.write_text(
        _MIXED_FILE.replace("render_footer", "updated_footer").replace(
            _FOOTER, "<p>The replacement footer contains different searchable text.</p>"
        ),
        encoding="utf-8",
    )
    expected = pipeline_bridge.parse_file_callback(
        str(path), index_unknown_files=True
    )
    read_text = Path.read_text
    changed = False

    def read_then_change(
        source: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        """Change the file on disk after capturing its original text."""
        nonlocal changed
        content = read_text(source, encoding=encoding, errors=errors, newline=newline)
        if source == path and not changed:
            if change == "replace":
                replacement.replace(path)
            else:
                path.unlink()
            changed = True
        return content

    monkeypatch.setattr(Path, "read_text", read_then_change)

    result = pipeline_bridge.parse_file_callback(str(path), index_unknown_files=True)

    assert changed
    assert result == expected


def test_paragraph_partly_inside_php_is_kept_whole(tmp_path: Path) -> None:
    path = tmp_path / "demo.module"
    paragraph = f"{_FUNCTION} ?>{_FOOTER}"
    path.write_text(f"<?php\n\n{paragraph}\n", encoding="utf-8")

    language, chunks, skip = pipeline_bridge.parse_file_callback(
        str(path), index_unknown_files=True
    )

    assert (language, skip) == ("php", None)
    assert any(
        (chunk["code"], chunk["start_line"], chunk["end_line"]) == (_FUNCTION, 3, 5)
        for chunk in chunks
        if chunk["language"] == "php"
    )
    assert [
        (chunk["code"], chunk["start_line"], chunk["end_line"])
        for chunk in chunks
        if chunk["language"] == "text"
    ] == [(paragraph, 3, 5)]


@pytest.mark.parametrize("route", _ROUTES)
def test_rejected_drupal_file_keeps_legacy_text(tmp_path: Path, route: str) -> None:
    path = tmp_path / "demo.install"
    path.write_text(
        "#!/bin/sh\necho 'This script quotes <?php without opening a PHP program.'\n",
        encoding="utf-8",
    )
    text_parser = create_parser_for_language(Language.TEXT)
    parsed_chunks = text_parser.parse_file(path, FileId(0))
    legacy_chunks = [chunk.to_dict() for chunk in parsed_chunks]
    assert legacy_chunks

    result = _parse_via_route(path, route, index_unknown_files=True)

    assert result == ("text", legacy_chunks, None, None)


@pytest.mark.parametrize("route", _ROUTES)
@pytest.mark.parametrize(
    ("content", "index_unknown_files", "skip"),
    [
        pytest.param(b"<p>Not PHP</p>", False, "Unknown file type", id="flag-off"),
        pytest.param(b"\x00<?php\n", True, "binary_file", id="nul-first"),
    ],
)
def test_rejected_drupal_file_keeps_skip_tokens(
    tmp_path: Path, route: str, content: bytes, index_unknown_files: bool, skip: str
) -> None:
    path = tmp_path / "demo.engine"
    path.write_bytes(content)

    result = _parse_via_route(path, route, index_unknown_files=index_unknown_files)

    assert result == ("", [], None, skip)


@pytest.mark.parametrize("extension", [".php", ".phtml"])
def test_ordinary_php_extensions_do_not_add_text(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"demo{extension}"
    path.write_text(_MIXED_FILE, encoding="utf-8")
    without_flag = pipeline_bridge.parse_file_callback(str(path))

    with_flag = pipeline_bridge.parse_file_callback(
        str(path), index_unknown_files=True
    )

    assert with_flag == without_flag
    language, chunks, skip = with_flag
    assert (language, skip) == ("php", None)
    assert {chunk["language"] for chunk in chunks} == {"php"}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", ["live", "bulk"])
async def test_mixed_chunk_languages_and_text_survive_storage(
    tmp_path: Path, entry_point: str
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    path = root / "demo.inc"
    path.write_text(_MIXED_FILE, encoding="utf-8")
    db_path = tmp_path / "chunks.db"
    config = Config(
        target_dir=root,
        database={"provider": "duckdb", "path": db_path},
        indexing={"index_unknown_files": True},
        embeddings_disabled=True,
    )
    provider = DuckDBProvider(db_path, base_directory=root)
    provider.connect()
    coordinator = IndexingCoordinator(provider, base_directory=root, config=config)

    try:
        if entry_point == "live":
            await coordinator.process_file(path, skip_embeddings=True)
        else:
            await coordinator.process_directory(root, patterns=["**/*.inc"])
        # What: a literal footer phrase. Why: exercise the regex search API.
        # Example: "archive footer lists searchable notes".
        hits, _ = await provider.search_regex_async(
            "archive footer lists searchable notes"
        )
    finally:
        provider.disconnect()

    with duckdb.connect(str(db_path), read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT f.language, c.language, c.code, c.start_line, c.end_line
            FROM files f JOIN chunks c ON c.file_id = f.id
            WHERE f.path = 'demo.inc' AND c.chunk_type IN ('function', 'paragraph')
            ORDER BY c.start_line
            """
        ).fetchall()
    assert rows == [("php", "php", _FUNCTION, 3, 5), ("php", "text", _FOOTER, 9, 9)]
    search_matches = [(hit["file_path"], hit["content"]) for hit in hits]
    assert search_matches == [("demo.inc", _FOOTER)]
