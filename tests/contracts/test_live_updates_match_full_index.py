"""Compare settled filesystem-driven updates with a fresh native index."""

import asyncio
import json
import os
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from pprint import pformat
from typing import Any, NamedTuple

import duckdb
import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.utils.path_utils import get_relative_path_safe
from chunkhound.database_factory import create_services
from chunkhound.embeddings import EmbeddingManager
from chunkhound.pipeline_bridge import parse_batch_callback
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.realtime.events import RealtimeMutation, normalize_file_path
from chunkhound.services.realtime.service import RealtimeIndexingService
from chunkhound.services.search_service import SearchService
from chunkhound.services.search_service_protocol import SearchServiceProtocol
from tests.contracts.mock_embed import (
    MOCK_DIMS,
    MOCK_MODEL,
    MOCK_PROVIDER,
    MockEmbeddingProvider,
    embed_texts,
)
from tests.contracts.pipeline_harness import default_rust_config
from tests.utils.windows_compat import realtime_backend_for_tests

_EMBEDDINGS = f"embeddings_{MOCK_DIMS}"
_CONFIG_LIMIT_KB = 20
_POLL_SECONDS = 0.05
_SETTLE_SECONDS = 30
_DRUPAL_FUNCTION = "function render_footer($title) {\n  return strtoupper($title);\n}"
_DRUPAL_FOOTER = (
    "<p>The archive footer lists searchable notes from the previous release.</p>"
)


class MetadataMismatchError(Exception):
    """Report differing chunk metadata after both indexes have settled."""


class _Chunk(NamedTuple):
    path: str | None
    chunk_type: str
    symbol: str | None
    code: str
    start_line: int | None
    end_line: int | None
    start_byte: int | None
    end_byte: int | None
    language: str | None


type _Vector = tuple[str, str, int, tuple[float, ...] | None]
type _FileRow = tuple[str, str | None, str | None]
type _ChunkRow = tuple[_Chunk, tuple[_Vector, ...]]


@dataclass
class _Rows:
    """Describe stored content independently of database-local row IDs."""

    files: Counter[_FileRow]
    chunks: Counter[_ChunkRow]
    orphan_vectors: dict[int, list[_Vector]]
    metadata: list[tuple[_Chunk, str | None]] = field(compare=False)


def _read_rows(query: Callable[[str], list[tuple[Any, ...]]]) -> _Rows:
    """Keep every chunk, even when it has no vector, and retain vector ownership."""
    # The live skip route stores 'unknown'; the native skip route stores NULL.
    files = Counter(
        (path, None if language == "unknown" else language, reason)
        for path, language, reason in query(
            "SELECT path, language, skip_reason FROM files"
        )
    )
    vectors: dict[int, list[_Vector]] = defaultdict(list)
    if query(
        "SELECT table_name FROM information_schema.tables "
        f"WHERE table_name = '{_EMBEDDINGS}'"
    ):
        for chunk_id, provider, model, dims, vector in query(
            f"SELECT chunk_id, provider, model, dims, embedding FROM {_EMBEDDINGS} "
            "ORDER BY provider, model, dims, embedding"
        ):
            values = tuple(vector) if vector is not None else None
            vectors[chunk_id].append((provider, model, dims, values))

    chunks: Counter[_ChunkRow] = Counter()
    metadata = []
    for chunk_id, raw_metadata, *columns in query(
        """
        SELECT c.id, c.metadata, f.path, c.chunk_type, c.symbol, c.code,
               c.start_line, c.end_line, c.start_byte, c.end_byte, c.language
        FROM chunks c LEFT JOIN files f ON f.id = c.file_id
        """
    ):
        chunk = _Chunk(*columns)
        chunks[chunk, tuple(vectors.pop(chunk_id, ()))] += 1
        metadata.append((chunk, raw_metadata))
    return _Rows(files, chunks, dict(vectors), metadata)


def _full_index(
    root: Path, db_dir: Path, *, index_unknown_files: bool
) -> tuple[Path, _Rows]:
    """Run the native pipeline without Python-side embedding repair."""
    from chunkhound_native import IndexingPipeline

    db_dir.mkdir()
    db_path = db_dir / "chunks.db"
    files = [
        (str(path), get_relative_path_safe(path, root).as_posix())
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]
    pipeline = IndexingPipeline(
        default_rust_config(
            db_dir,
            skip_embeddings=False,
            embedding_provider=MOCK_PROVIDER,
            embedding_model=MOCK_MODEL,
            config_file_size_threshold_kb=_CONFIG_LIMIT_KB,
        )
    )
    report = pipeline.run(
        files=files,
        parse_batch_callback=partial(
            parse_batch_callback, index_unknown_files=index_unknown_files
        ),
        embed_batch_callback=embed_texts,
        progress_callback=None,
        incremental=False,
    )
    assert report.errors == []
    if not files and not db_path.exists():
        # Rust short-circuits an empty first scan. Create its empty schema so
        # both SQL reads and the search after a delete still run against a DB.
        empty = DuckDBProvider(db_path, base_directory=root)
        empty.connect()
        empty.disconnect()
    assert db_path.is_file(), f"Native indexing did not create {db_path}"
    with duckdb.connect(str(db_path)) as conn:
        return db_path, _read_rows(lambda sql: conn.execute(sql).fetchall())


def _unsettled(service: RealtimeIndexingService) -> list[str]:
    """Report outstanding work, including embedding work outside the queues."""
    coverage = service._embedding_coverage
    conditions = {
        "event_queue": service.event_queue.qsize(),
        "file_queue": service.file_queue.qsize(),
        "pending_mutations": len(service._pending_mutations),
        "pending_debounce": len(service._pending_debounce),
        "reserved_follow_ups": len(service._reserved_follow_up_change_generations),
        "active_processing": service._active_processing_count,
        "chunks_in_flight": len(service._chunks_in_flight),
        "chunks_to_retry": len(service._chunks_to_retry),
        "embed_retry_at": service._embed_retry_at is not None,
        "coverage_dirty": service._coverage_dirty,
        "not_waiting_for_work": service._idle_wait_scope is None,
    }
    outstanding = [f"{name}={value}" for name, value in conditions.items() if value]
    if coverage["status"] != "measured" or coverage["missing_chunks"] != 0:
        outstanding.append(f"embedding_coverage={coverage}")
    return outstanding


def _assert_no_live_errors(
    service: RealtimeIndexingService, step: str, allowed_failed: set[str]
) -> None:
    assert not service._processing_error_count, (
        step,
        service._processing_error_count,
        service._last_error or service._last_warning,
    )
    assert service._last_error is None, (step, service._last_error)
    assert not service._rejected_chunks, (step, service._rejected_chunks)
    failures = {name for name in service.failed_files if Path(name).exists()}
    assert not failures - allowed_failed, (step, failures - allowed_failed)


def _assert_equal_rows(step: str, live: _Rows, full: _Rows, busy: list[str]) -> None:
    if live != full or busy:
        pytest.fail(
            f"{step}: unsettled conditions: {busy or 'none'}\n"
            f"Live-only file rows: {pformat(live.files - full.files)}\n"
            f"Full-only file rows: {pformat(full.files - live.files)}\n"
            f"Live-only chunk/vector rows: {pformat(live.chunks - full.chunks)}\n"
            f"Full-only chunk/vector rows: {pformat(full.chunks - live.chunks)}\n"
            f"Live vectors without a chunk: {pformat(live.orphan_vectors)}"
        )


@dataclass
class _Comparison:
    """Retain the compared rows and the native index for follow-up assertions."""

    live: _Rows
    full: _Rows
    full_db: Path


@dataclass
class _LiveProject:
    """Drive a watched project through disk writes and verify each revision."""

    root: Path
    service: RealtimeIndexingService
    db: DuckDBProvider
    index_unknown_files: bool
    finishes: list[tuple[str, bool]] = field(default_factory=list)
    step_number: int = 0

    def _rows(self) -> _Rows:
        return _read_rows(
            lambda sql: [tuple(row.values()) for row in self.db.execute_query(sql)]
        )

    async def compare(
        self,
        step: str,
        paths: set[str],
        *,
        skipped: str | None = None,
        recovering: Path | None = None,
    ) -> _Comparison:
        """Wait for parity and idle after a write.

        A failure recorded while the file was skipped or absent can linger
        until the next processing attempt finishes.
        """
        expected_failed = (
            {normalize_file_path(self.root / skipped)} if skipped else set()
        )
        prior_failure = (
            {normalize_file_path(recovering)} & self.service.failed_files
            if recovering is not None
            else set()
        )
        first_finish = len(self.finishes)
        _assert_no_live_errors(self.service, step, expected_failed | prior_failure)
        self.step_number += 1
        full_dir = self.root.parent / f"full-{self.step_number}"
        full_db, full = await asyncio.to_thread(
            _full_index,
            self.root,
            full_dir,
            index_unknown_files=self.index_unknown_files,
        )
        assert {path for path, _, _ in full.files} == paths, step
        chunk_paths = paths - {skipped} if skipped is not None else paths
        assert {chunk.path for chunk, _ in full.chunks} == chunk_paths, step
        assert all(
            vectors and all(vector is not None for _, _, _, vector in vectors)
            for _, vectors in full.chunks
        ), (step, "native index has chunks without vectors")
        assert not full.orphan_vectors, (step, full.orphan_vectors)

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_SECONDS
        while True:
            allowed_failed = expected_failed
            if prior_failure and not any(
                name in prior_failure for name, _ in self.finishes[first_finish:]
            ):
                allowed_failed = expected_failed | prior_failure
            _assert_no_live_errors(self.service, step, allowed_failed)
            busy = _unsettled(self.service)
            if loop.time() >= deadline:
                _assert_equal_rows(step, self._rows(), full, busy)
                pytest.fail(f"{step}: index did not settle within {_SETTLE_SECONDS}s")
            if not busy and self._rows() == full:
                break
            await asyncio.sleep(_POLL_SECONDS)

        live = self._rows()
        _assert_no_live_errors(self.service, step, expected_failed)
        _assert_equal_rows(step, live, full, _unsettled(self.service))
        assert {path for path, _, _ in live.files} == paths, step
        assert {chunk.path for chunk, _ in live.chunks} == chunk_paths, step
        # Later steps may lack the index because sparse tables defer rebuilding.
        if self.step_number == 1:
            self.db.ensure_all_hnsw_indexes()
            assert self.db.get_existing_vector_indexes(_EMBEDDINGS), step
        return _Comparison(live, full, full_db)


@pytest.fixture
async def live_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> AsyncIterator[_LiveProject]:
    index_unknown_files = getattr(request, "param", False)
    monkeypatch.setattr("chunkhound.registry._registry", None)
    root = tmp_path.resolve() / "project"
    (root / "sub" / "nested").mkdir(parents=True)
    db_dir = root.parent / "live"
    db_dir.mkdir()
    db_path = db_dir / "chunks.db"
    config = Config(
        target_dir=root,
        database={"path": str(db_dir), "provider": "duckdb"},
        indexing={
            "include": ["**/*.py", "**/*.hs", "**/*.json", "**/*.inc"],
            "index_unknown_files": index_unknown_files,
            "realtime_backend": realtime_backend_for_tests(),
            "config_file_size_threshold_kb": _CONFIG_LIMIT_KB,
        },
    )
    manager = EmbeddingManager()
    manager.register_provider(MockEmbeddingProvider())
    services = create_services(db_path, config, manager)
    db = services.provider
    assert isinstance(db, DuckDBProvider)
    db.connect()
    service = RealtimeIndexingService(services, config)
    project = _LiveProject(root, service, db, index_unknown_files)
    record_finished = service._record_processing_finished

    def record_finish(path: Path | str, *, completed: bool) -> None:
        record_finished(path, completed=completed)
        project.finishes.append((str(path), completed))

    monkeypatch.setattr(service, "_record_processing_finished", record_finish)
    try:
        await service.start(root)
        assert service.monitoring_ready.is_set(), "watcher did not become ready"
        yield project
    finally:
        try:
            await service.stop()
        finally:
            db.disconnect()


def _write(path: Path, text: str) -> None:
    """Advance the mtime even when a same-size edit lands on the same clock tick."""
    previous_mtime = path.stat().st_mtime_ns if path.exists() else None
    path.write_text(text, encoding="utf-8", newline="\n")
    stat = path.stat()
    if previous_mtime is not None and stat.st_mtime_ns <= previous_mtime:
        os.utime(path, ns=(stat.st_atime_ns, previous_mtime + 1_000_000))


def _function(name: str) -> str:
    """Make a function large enough to retain its own chunk."""
    body = "".join(
        f"    {name}_{i} = compute_{name}(value, {i}) + other_{name}_table[{i}]\n"
        for i in range(30)
    )
    return f"def {name}(value):\n{body}    return {name}_0\n\n\n"


async def test_live_edits_keep_chunk_positions_and_identical_occurrences(
    live_project: _LiveProject,
) -> None:
    python = live_project.root / "positions.py"
    before = "".join(_function(name) for name in ("alpha", "beta", "gamma"))
    _write(python, before)
    await live_project.compare("write Python functions", {"positions.py"})

    _write(python, "# added above\n" * 10 + before)
    await live_project.compare("add lines above unchanged functions", {"positions.py"})

    haskell = live_project.root / "Items.hs"
    note = "-- repeated note\n\n"
    head = "module Items where\n\nitem0 :: Int\nitem0 = 0\n\n" + note
    tail = "item1 :: Int\nitem1 = 1\n\n" + note + "item2 :: Int\nitem2 = 2\n\n" + note
    _write(haskell, head + tail)
    await live_project.compare("write Haskell chunks", {"Items.hs", "positions.py"})

    _write(haskell, head + "extra :: Int\nextra = 9\n\n" + note + tail)
    compared = await live_project.compare(
        "insert another identical Haskell chunk", {"Items.hs", "positions.py"}
    )
    repeated_lines = Counter(
        chunk.start_line
        for chunk, _ in compared.live.chunks.elements()
        if chunk.path == "Items.hs" and chunk.code.strip() == note.strip()
    )
    assert repeated_lines == Counter({6: 1, 11: 1, 16: 1, 21: 1})


async def test_moved_file_is_only_indexed_at_its_new_path(
    live_project: _LiveProject,
) -> None:
    original = live_project.root / "item.py"
    sub = live_project.root / "sub" / "item.py"
    nested = live_project.root / "sub" / "nested" / "item.py"
    _write(original, "def original():\n    return 1\n")
    await live_project.compare("write original file", {"item.py"})

    original.rename(sub)
    await live_project.compare("move into subfolder", {"sub/item.py"})

    sub.rename(nested)
    await live_project.compare("move into nested folder", {"sub/nested/item.py"})

    nested.unlink()
    await live_project.compare("delete nested file", set())
    # A late change event can mark the path failed while it is absent.
    live_project.service.failed_files.add(normalize_file_path(nested))

    _write(nested, "def replacement():\n    return 2\n")
    await live_project.compare(
        "recreate nested file", {"sub/nested/item.py"}, recovering=nested
    )


async def test_two_deletes_in_one_batch_leave_only_the_edited_file(
    live_project: _LiveProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = live_project.root
    edited, first, second = root / "edited.py", root / "first.py", root / "second.py"
    _write(edited, "def keep():\n    return 1\n")
    _write(first, "def discard_first():\n    return 2\n")
    _write(second, "def discard_second():\n    return 3\n")
    await live_project.compare("write files", {"edited.py", "first.py", "second.py"})

    service = live_project.service
    coordinator = service.services.indexing_coordinator
    process_file = coordinator.process_file
    process_delete_batch = service._process_delete_batch
    entered, release = asyncio.Event(), asyncio.Event()
    batches: list[list[Path]] = []

    async def hold_edit(path: Path, skip_embeddings: bool = False) -> dict[str, Any]:
        if path == edited:
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=12)
        return await process_file(path, skip_embeddings=skip_embeddings)

    async def observe_batch(mutations: list[tuple[RealtimeMutation, bool]]) -> None:
        batches.append(sorted(mutation.path for mutation, _ in mutations))
        await process_delete_batch(mutations)

    monkeypatch.setattr(coordinator, "process_file", hold_edit)
    monkeypatch.setattr(service, "_process_delete_batch", observe_batch)
    try:
        _write(edited, "def keep():\n    return 4\n")
        await asyncio.wait_for(entered.wait(), timeout=10)
        first.unlink()
        second.unlink()
        async with asyncio.timeout(10):
            while not {first, second} <= {
                mutation.path
                for _, _, mutation in service.file_queue._queue
                if mutation.operation == "delete"
            }:
                _assert_no_live_errors(service, "queue both deletes", set())
                await asyncio.sleep(_POLL_SECONDS)
    finally:
        release.set()

    await live_project.compare("apply both deletes and the edit", {"edited.py"})
    assert batches == [[first, second]]


async def test_json_parent_rename_replaces_child_symbols(
    live_project: _LiveProject,
) -> None:
    path = live_project.root / "settings.json"
    # The trailing comma is parseable but prevents formatted JSON metadata
    # from changing along with the symbols of the unchanged child chunks.
    before = (
        '{\n  "scripts": {\n    "build": "tsc --noEmit",\n'
        '    "check": "ruff check"\n  },\n  "name": "demo",\n}\n'
    )
    _write(path, before)
    await live_project.compare("write JSON with scripts", {"settings.json"})

    _write(path, before.replace('"scripts"', '"targets"'))
    compared = await live_project.compare("rename JSON parent", {"settings.json"})

    symbols = {chunk.symbol for chunk, _ in compared.live.chunks if chunk.symbol}
    assert {"targets.build", "targets.check"} <= symbols
    assert not any(symbol.startswith("scripts.") for symbol in symbols)


async def test_oversize_json_drops_stale_chunks_and_recovers_when_shrunk(
    live_project: _LiveProject,
) -> None:
    path = live_project.root / "settings.json"
    name = normalize_file_path(path)
    _write(path, '{"name": "small"}\n')
    await live_project.compare("write small JSON", {"settings.json"})

    _write(path, json.dumps({"items": ["padding"] * 2600}) + "\n")
    grown = await live_project.compare(
        "grow JSON past the size limit", {"settings.json"}, skipped="settings.json"
    )
    expected = Counter({("settings.json", "json", "large_config_file"): 1})
    assert grown.live.files == expected
    assert grown.full.files == expected
    assert live_project.service.failed_files <= {name}

    _write(path, '{"name": "small again"}\n')
    shrunk = await live_project.compare(
        "shrink JSON below the size limit", {"settings.json"}, recovering=path
    )
    expected = Counter({("settings.json", "json", None): 1})
    assert shrunk.live.files == expected
    assert shrunk.full.files == expected
    assert name not in live_project.service.failed_files


async def test_burst_of_saves_indexes_the_final_function_order(
    live_project: _LiveProject,
) -> None:
    path = live_project.root / "burst.py"
    functions = [f"def item_{n}():\n    return {n}\n" for n in range(24)]
    # Separate the short functions so the parser retains distinct chunks to move.
    gap = "\n" * 6
    _write(path, gap.join(functions))
    await live_project.compare("write initial function order", {"burst.py"})

    for rotation in range(1, 13):
        ordered = functions[rotation:] + functions[:rotation]
        if rotation == 12:
            ordered[-1] = "def final_revision():\n    return 2026\n"
        _write(path, gap.join(ordered))
    after_burst = len(live_project.finishes)
    await live_project.compare("settle after the burst of saves", {"burst.py"})

    assert (str(path), True) in live_project.finishes[after_burst:]


def _metadata(rows: _Rows) -> Counter[tuple[_Chunk, str]]:
    """Compare parsed metadata by chunk identity, treating SQL NULL as empty."""
    return Counter(
        (chunk, json.dumps(json.loads(raw) if raw is not None else {}, sort_keys=True))
        for chunk, raw in rows.metadata
    )


@pytest.mark.xfail(
    strict=True,
    raises=MetadataMismatchError,
    reason="Issue #205: native chunk metadata is lost",
)
async def test_live_chunk_metadata_matches_the_full_index(
    live_project: _LiveProject,
) -> None:
    _write(live_project.root / "settings.json", '{"name": "demo", "active": true}\n')
    compared = await live_project.compare("write JSON with metadata", {"settings.json"})

    live, full = _metadata(compared.live), _metadata(compared.full)
    assert any(json.loads(value) for _, value in live), "missing live metadata"
    if live != full:
        raise MetadataMismatchError(
            f"Live only: {live - full}\nFull only: {full - live}"
        )


class _SearchHit(NamedTuple):
    path: str
    symbol: str | None
    content: str
    chunk_type: str
    start_line: int | None
    end_line: int | None
    language: str | None


def _search_hits(search: SearchServiceProtocol, pattern: str) -> list[_SearchHit]:
    """Read every page so later hits cannot hide a stale path."""
    hits = []
    offset = 0
    while True:
        results, page = search.search_regex(pattern, page_size=1, offset=offset)
        hits.extend(
            _SearchHit(
                row["file_path"],
                row["name"],
                row["content"],
                row["chunk_type"],
                row["start_line"],
                row["end_line"],
                row["language"],
            )
            for row in results
        )
        if not page["has_more"]:
            return hits
        next_offset = page["next_offset"]
        assert next_offset > offset, page
        offset = next_offset


def _live_and_full_search_hits(
    live_project: _LiveProject, db_path: Path, pattern: str
) -> tuple[list[_SearchHit], list[_SearchHit]]:
    """Query both search services using the same regex and pagination."""
    live = _search_hits(live_project.service.services.search_service, pattern)
    provider = DuckDBProvider(db_path, base_directory=live_project.root)
    provider.connect()
    try:
        full = _search_hits(SearchService(provider), pattern)
    finally:
        provider.disconnect()
    return live, full


def _assert_search_paths(
    live_project: _LiveProject, db_path: Path, expected: set[str]
) -> list[str]:
    """Check both search services against the expected paths, not each other alone."""
    # What: a whole word. Why: boundaries exclude identifiers containing it.
    # Example: "return indexneedle + value".
    indexneedle_word = r"\bindexneedle\b"
    live_hits, full_hits = _live_and_full_search_hits(
        live_project, db_path, indexneedle_word
    )
    live = [hit.path for hit in live_hits]
    full = [hit.path for hit in full_hits]
    assert set(live) == set(full) == expected
    assert Counter(live) == Counter(full)
    return live


async def test_regex_search_follows_a_move_and_then_returns_no_hits(
    live_project: _LiveProject,
) -> None:
    original = live_project.root / "searchable.py"
    moved = live_project.root / "sub" / "searchable.py"
    code = (_function("first") + "\n" * 6 + _function("second")).replace(
        "return ", "return indexneedle + "
    )
    _write(original, code)
    before = await live_project.compare("write searchable file", {"searchable.py"})
    hits = _assert_search_paths(live_project, before.full_db, {"searchable.py"})
    assert len(hits) > 1, "the search must exercise more than one page"

    original.rename(moved)
    after = await live_project.compare("move searchable file", {"sub/searchable.py"})
    _assert_search_paths(live_project, after.full_db, {"sub/searchable.py"})

    moved.unlink()
    deleted = await live_project.compare("delete searchable file", set())
    _assert_search_paths(live_project, deleted.full_db, set())


def _assert_drupal_rows(
    compared: _Comparison,
    language: str | None,
    chunks: list[tuple[str, str, str, str]],
    *,
    skip_reason: str | None = None,
) -> None:
    """Check which PHP and text chunks survive the edit, including duplicates."""
    assert compared.live.files == Counter({("demo.inc", language, skip_reason): 1})
    assert Counter(
        (chunk.chunk_type, chunk.symbol, chunk.language, chunk.code)
        for chunk, _ in compared.live.chunks.elements()
    ) == Counter(chunks)


def _assert_drupal_search(
    project: _LiveProject,
    compared: _Comparison,
    term: str,
    expected_content: str | None,
) -> None:
    """Check that both indexes return the same searchable chunk or no hit."""
    live, full = _live_and_full_search_hits(project, compared.full_db, term)
    expected = [] if expected_content is None else [("demo.inc", expected_content)]
    assert Counter(live) == Counter(full)
    assert [(hit.path, hit.content) for hit in live] == expected


async def test_live_drupal_php_is_skipped_when_the_leading_tag_moves_and_recovers(
    live_project: _LiveProject,
) -> None:
    path = live_project.root / "demo.inc"
    paths = {path.name}
    leading_tag = f"<?php\n\n{_DRUPAL_FUNCTION}\n\n?>\n\n{_DRUPAL_FOOTER}\n"
    late_tag = f"{_DRUPAL_FOOTER}\n\n<?php\n\n{_DRUPAL_FUNCTION}\n"
    replacement = _DRUPAL_FUNCTION.replace("render_footer", "render_replacement")

    _write(path, leading_tag)
    initial = await live_project.compare("index a leading PHP tag", paths)
    _assert_drupal_rows(
        initial, "php", [("function", "render_footer", "php", _DRUPAL_FUNCTION)]
    )
    _assert_drupal_search(live_project, initial, "render_footer", _DRUPAL_FUNCTION)

    _write(path, late_tag)
    skipped = await live_project.compare(
        "move the PHP tag after the footer", paths, skipped=path.name
    )
    _assert_drupal_rows(skipped, None, [], skip_reason="Unknown file type")
    assert not skipped.live.orphan_vectors
    _assert_drupal_search(live_project, skipped, "render_footer", None)

    _write(path, leading_tag.replace(_DRUPAL_FUNCTION, replacement))
    recovered = await live_project.compare(
        "restore PHP with a new function", paths, recovering=path
    )
    _assert_drupal_rows(
        recovered, "php", [("function", "render_replacement", "php", replacement)]
    )
    _assert_drupal_search(live_project, recovered, "render_replacement", replacement)
    _assert_drupal_search(live_project, recovered, "render_footer", None)


@pytest.mark.parametrize(
    "live_project", [True], indirect=True, ids=["index-unknown-files"]
)
async def test_live_drupal_php_and_text_stay_searchable_as_the_tag_moves(
    live_project: _LiveProject,
) -> None:
    path = live_project.root / "demo.inc"
    paths = {path.name}
    leading_tag = f"<?php\n\n{_DRUPAL_FUNCTION}\n\n?>\n\n{_DRUPAL_FOOTER}\n"
    late_tag = f"{_DRUPAL_FOOTER}\n\n<?php\n\n{_DRUPAL_FUNCTION}\n"
    php_and_footer = [
        ("function", "render_footer", "php", _DRUPAL_FUNCTION),
        ("paragraph", "paragraph_9", "text", _DRUPAL_FOOTER),
    ]

    _write(path, leading_tag)
    initial = await live_project.compare("index PHP and its footer", paths)
    _assert_drupal_rows(initial, "php", php_and_footer)
    _assert_drupal_search(live_project, initial, "render_footer", _DRUPAL_FUNCTION)
    _assert_drupal_search(live_project, initial, "archive footer", _DRUPAL_FOOTER)

    _write(path, late_tag)
    text = await live_project.compare("index the late-tag file as text", paths)
    _assert_drupal_rows(
        text,
        "text",
        [
            ("paragraph", "paragraph_1", "text", _DRUPAL_FOOTER),
            ("paragraph", "paragraph_5", "text", _DRUPAL_FUNCTION),
        ],
    )
    _assert_drupal_search(live_project, text, "render_footer", _DRUPAL_FUNCTION)
    _assert_drupal_search(live_project, text, "archive footer", _DRUPAL_FOOTER)

    _write(path, leading_tag)
    restored = await live_project.compare("restore PHP without duplicate text", paths)
    _assert_drupal_rows(restored, "php", php_and_footer)
    _assert_drupal_search(live_project, restored, "render_footer", _DRUPAL_FUNCTION)
    _assert_drupal_search(live_project, restored, "archive footer", _DRUPAL_FOOTER)
