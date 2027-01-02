"""Exercise PHP import evidence against a real index and synthesis prompt."""

import asyncio
import io
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import pytest
import xxhash
from loguru import logger

from chunkhound.core.config.config import Config
from chunkhound.core.config.research_config import ResearchConfig
from chunkhound.core.models.chunk import Chunk
from chunkhound.core.models.file import File
from chunkhound.core.types import ChunkType, FileId, FilePath, Language, LineNumber
from chunkhound.database_factory import DatabaseServices
from chunkhound.interfaces.embedding_provider import RerankResult
from chunkhound.interfaces.llm_provider import (
    LLMResponse,
    OutputLimitMetadata,
    OutputLimitPolicy,
)
from chunkhound.mcp_server.tools import _DiffResearchProvider, deep_research_impl
from chunkhound.parsers.mappings.php_names import declarations_from_source
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.clustering_service import ClusterGroup
from chunkhound.services.embedding_service import EmbeddingService
from chunkhound.services.indexing_coordinator import IndexingCoordinator
from chunkhound.services.research.shared.changed_sources import (
    EXCERPT_SEPARATOR,
    apply_changed_sources_note,
    current_changed_sources,
)
from chunkhound.services.research.shared.evidence_ledger import EvidenceLedger
from chunkhound.services.research.shared.exploration import (
    BFSExplorationStrategy,
    ParallelExplorationStrategy,
    WideCoverageStrategy,
)
from chunkhound.services.research.shared.exploration.additional_imports import (
    place_import_evidence,
    read_import_evidence,
)
from chunkhound.services.research.shared.file_reader import (
    BudgetedSourceExcerpt,
    FileReader,
)
from chunkhound.services.research.shared.import_resolution_helper import (
    ImportResolutionState,
    _fetch_import_chunks,
    resolve_and_fetch_imports,
)
from chunkhound.services.research.shared.import_resolver import (
    ImportResolution,
    ImportResolverService,
)
from chunkhound.services.research.shared.models import ResearchContext
from chunkhound.services.research.shared.php_index_imports import (
    find_indexed_php_imports,
)
from chunkhound.services.research.v1.pluggable_research_service import (
    PluggableResearchService,
)
from chunkhound.services.search_service import SearchService
from chunkhound.services.web_research_service import _TransientProvider


class ObservedIndex(DuckDBProvider):
    """Record candidate scans while sending them to the real database."""

    candidate_queries: list[list[Any] | None]
    candidate_paths: list[str]
    unreadable_queries: list[list[Any] | None]
    fail_query = False
    fail_unreadable_query = False

    def execute_query(
        self, query: str, params: list[Any] | None = None
    ) -> list[dict[str, Any]]:
        if "regexp_matches(c.code" in query:
            self.candidate_queries.append(params)
            if self.fail_query:
                return super().execute_query("SELECT * FROM missing_chunks")
            rows = super().execute_query(query, params)
            self.candidate_paths.extend(row["path"] for row in rows)
            return rows
        if "SELECT f.path, c.chunk_type" in query:
            self.unreadable_queries.append(params)
            if self.fail_unreadable_query:
                return super().execute_query("SELECT * FROM missing_chunks")
        return super().execute_query(query, params)


@pytest.fixture
def index(tmp_path: Path) -> Iterator[ObservedIndex]:
    root = tmp_path / "project"
    root.mkdir()
    db = ObservedIndex(tmp_path / "chunks.db", base_directory=root)
    db.candidate_queries = []
    db.candidate_paths = []
    db.unreadable_queries = []
    db.connect()
    try:
        yield db
    finally:
        db.disconnect()


@pytest.fixture
def resolver() -> ImportResolverService:
    return ImportResolverService(ParserFactory())


def _write(index: DuckDBProvider, path: str, code: str) -> Path:
    """Write working-tree source independently of the stored revision."""
    target = index.get_base_directory() / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(code.encode())
    return target


def _seed(
    index: DuckDBProvider,
    path: str,
    code: str,
    kind: ChunkType = ChunkType.CLASS,
    *,
    score: float = 0.9,
    constant: str | None = None,
) -> dict:
    """Store a source revision with a chunk and return a selected hit for it."""
    source = _write(index, path, code)
    file_id = index.insert_file(
        File(
            path=FilePath(path),
            mtime=source.stat().st_mtime,
            size_bytes=len(code.encode()),
            content_hash=xxhash.xxh3_64(source.read_bytes()).hexdigest(),
            language=Language.PHP,
        )
    )
    index.insert_chunks_batch(
        [
            Chunk(
                symbol=source.stem,
                start_line=LineNumber(1),
                end_line=LineNumber(len(code.splitlines())),
                code=code,
                chunk_type=kind,
                file_id=FileId(file_id),
                language=Language.PHP,
                metadata={"constants": [{"name": constant, "value": "1"}]}
                if constant
                else {},
            )
        ]
    )
    hit = index.get_chunks_by_file_id(file_id, as_model=False)[0]
    return {
        **hit,
        "file_path": path,
        "content": code,
        "content_hash": xxhash.xxh3_64(source.read_bytes()).hexdigest(),
        "rerank_score": score,
    }


def _services(index: Any, embeddings: Any = None) -> DatabaseServices:
    """Wire the real index and search around an optional embedding provider."""
    return DatabaseServices(
        provider=index,
        indexing_coordinator=IndexingCoordinator(index, index.get_base_directory()),
        search_service=SearchService(index, embeddings),
        embedding_service=EmbeddingService(index),
    )


def _composer(index: ObservedIndex) -> None:
    """Write Composer metadata pointing at a separate indexed directory."""
    _write(
        index, "composer.json", json.dumps({"autoload": {"psr-4": {"Psr\\": "psr"}}})
    )


def _paths(chunks: list[dict]) -> list[str]:
    """List hit paths, keeping their returned order and duplicates visible."""
    return [chunk["file_path"] for chunk in chunks]


async def _imports(
    index: ObservedIndex,
    resolver: ImportResolverService,
    *sources: str,
    limit: int = 10,
    path_filter: str | None = None,
) -> tuple[list[str], list[str]]:
    """Resolve existing and additional hits through the research entry point."""
    state = ImportResolutionState()
    today = await resolve_and_fetch_imports(
        [{"file_path": source} for source in sources],
        resolver,
        _services(index),
        ResearchConfig(import_resolution_max_files=limit),
        path_filter=path_filter,
        import_state=state,
    )
    return _paths(today), _paths(state.extra_chunks())


@pytest.mark.parametrize("kind", ["class", "interface", "trait", "enum"])
async def test_unique_live_type_resolves_in_import_order(index, resolver, kind):
    _write(index, "main.php", "<?php use LiB\\tASK;\nuse Legacy_Task;\n")
    for path, code in (
        ("z.php", f"<?php namespace Lib; {kind} /* separator */ Task {{}}"),
        ("a.php", "<?php class Legacy_Task {}"),
        ("other.php", "<?php namespace Lib; class TaskList {}"),
        ("legacy.php", "<?php class LegacyXTask {}"),
    ):
        await _index_php(index, _write(index, path, code))

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert list(dict.fromkeys(new)) == ["z.php", "a.php"]
    _assert_one_candidate_query(index, "task|legacy_task")
    assert index.candidate_paths == ["a.php", "z.php"]


def _assert_one_candidate_query(index: ObservedIndex, names: str) -> None:
    """Check that both bound patterns search the same batched short names."""
    (params,) = index.candidate_queries
    assert params is not None
    code, symbol = params
    assert f"(?:{names})" in code
    assert symbol.startswith(f"^(?:{names})")
    assert index.unreadable_queries == []


async def _index_php(index: ObservedIndex, target: Path) -> None:
    """Store the real parser's chunks and the current source hash."""
    await _index_source(index, target, Language.PHP)


async def _index_source(index: ObservedIndex, target: Path, language: Language) -> None:
    """Store chunks produced by a real language parser."""
    coordinator = _services(index).indexing_coordinator
    coordinator.add_language_parser(language, ParserFactory().create_parser(language))
    indexed = await coordinator.process_file(target, skip_embeddings=True)
    assert indexed["status"] == "success"


@pytest.mark.parametrize("source", ["main.php", "main.module"])
@pytest.mark.parametrize("at_root", [True, False], ids=["project-cwd", "other-cwd"])
async def test_indexed_php_import_is_independent_of_cwd(
    index, resolver, tmp_path, monkeypatch, source, at_root
):
    _write(index, source, "<?php use Lib\\Task;")
    target = _write(index, "odd/x.inc", "<?php namespace Lib; class Task {}")
    await _index_php(index, target)
    monkeypatch.chdir(index.get_base_directory() if at_root else tmp_path)

    today, new = await _imports(index, resolver, source)

    assert today == []
    assert set(new) == {"odd/x.inc"}


async def test_missing_project_source_does_not_read_from_cwd(
    index, resolver, tmp_path, monkeypatch
):
    (tmp_path / "main.module").write_text("<?php use Lib\\Task;", encoding="utf-8")
    _seed(index, "Task.php", "<?php namespace Lib; class Task {}")
    monkeypatch.chdir(tmp_path)

    result = await _imports(index, resolver, "main.module")

    assert result == ([], [])


@pytest.mark.parametrize("duplicate", [False, True], ids=["unique", "ambiguous"])
@pytest.mark.parametrize(
    ("name", "declaration"),
    [
        pytest.param("Task", "// Implementation class\nclass Task {}", id="class"),
        pytest.param("Task", "// The interface\ninterface Task {}", id="interface"),
        pytest.param("Task", "// This enum\nenum Task {}", id="enum"),
        pytest.param("Task", "# trait\ntrait Task {}", id="trait"),
        pytest.param("Task", "// class\nfinal class Task {}", id="final"),
        pytest.param("Task", "// class\n// enum\nclass Task {}", id="two-comments"),
        pytest.param("Task", f"class /* {'word ' * 400}*/ Task {{}}", id="split"),
        pytest.param("Enum", "class Enum extends Foo {}", id="keyword-name"),
        pytest.param(
            "Task",
            "final class /* note */ Task {\n"
            "    public function run(): int { return 7; }\n}",
            id="method",
        ),
    ],
)
async def test_lookup_uses_the_php_parsers_real_indexed_declaration(
    index, resolver, name, declaration, duplicate
):
    _write(index, "main.php", f"<?php use Lib\\{name};")
    target = _write(index, "A.php", f"<?php\nnamespace Lib;\n{declaration}\n")
    await _index_php(index, target)
    if duplicate:
        other = _write(index, "Z.php", f"<?php namespace Lib; class {name} {{}}")
        await _index_php(index, other)

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == (set() if duplicate else {"A.php"})
    _assert_one_candidate_query(index, name.lower())
    assert index.candidate_paths == (["A.php", "Z.php"] if duplicate else ["A.php"])


@pytest.mark.parametrize("name", ["TaskList", "Taské"])
async def test_declaration_with_longer_name_is_not_a_candidate(index, resolver, name):
    _write(index, "main.php", "<?php use Lib\\Task;")
    target = _write(index, "A.php", f"<?php namespace Lib; class {name} {{}}")
    await _index_php(index, target)

    assert await _imports(index, resolver, "main.php") == ([], [])
    assert index.candidate_paths == []


async def test_unicode_case_is_verified_on_disk_not_in_sql(index, resolver):
    _write(index, "main.php", "<?php use Lib\\ÉTAGE;")
    right = _write(index, "Right.php", "<?php namespace Lib; class Étage {}")
    other = _write(index, "Other.php", "<?php namespace Lib; class étage {}")
    await _index_php(index, right)
    await _index_php(index, other)

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"Right.php"}
    assert index.candidate_paths == ["Other.php", "Right.php"]


@pytest.mark.parametrize("filter_arg", [None, "src/"])
async def test_duplicate_declaration_even_outside_filter_blocks_resolution(
    index, resolver, filter_arg
):
    _write(index, "main.php", "<?php use Lib\\Task;")
    first = _write(index, "src/One.php", "<?php namespace Lib; class Task {}")
    second = _write(
        index, "other/Two.php", "<?php namespace lib; class /* comment */ TASK {}"
    )
    await _index_php(index, first)
    await _index_php(index, second)

    result = await _imports(index, resolver, "main.php", path_filter=filter_arg)

    assert result == ([], [])
    _assert_one_candidate_query(index, "task")
    assert index.candidate_paths == ["other/Two.php", "src/One.php"]


@pytest.mark.parametrize(
    "stale", ["renamed", "deleted", "outside", "directory", "loop", "non-directory"]
)
async def test_stale_candidate_cannot_block_live_match(
    index, resolver, tmp_path, stale
):
    _write(index, "main.php", "<?php use Lib\\Task;")
    code = "<?php namespace Lib; class Task {}"
    await _index_php(index, _write(index, "src/Valid.php", code))
    suspect = _write(index, "other/Stale.php", code)
    await _index_php(index, suspect)
    suspect.unlink()
    if stale == "renamed":
        suspect.write_text("<?php namespace Lib; class Other {}", encoding="utf-8")
    elif stale == "outside":
        outside = tmp_path / "Outside.php"
        outside.write_text(code, encoding="utf-8")
        suspect.symlink_to(outside)
    elif stale == "directory":
        suspect.mkdir()
    elif stale == "loop":
        suspect.symlink_to(suspect.name)
    elif stale == "non-directory":
        suspect.parent.rmdir()
        suspect.parent.write_text(code, encoding="utf-8")

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"src/Valid.php"}
    _assert_one_candidate_query(index, "task")


def _deny_candidate_read(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    """Deny reads of one working-tree file after it has been indexed."""
    target = target.resolve()
    read_bytes = Path.read_bytes

    def read(path: Path) -> bytes:
        """Deny only the selected read."""
        if path == target:
            raise PermissionError("Reading this candidate is not permitted")
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read)


@pytest.mark.parametrize("real", ["Real.php", "Real.module"])
async def test_lookup_uses_indexed_file_language(index, real):
    code = "<?php namespace Lib; class Task {}"
    python = _write(index, "x.py", f'class Task:\n    """{code}"""\n')
    await _index_source(index, python, Language.PYTHON)
    await _index_php(index, _write(index, real, code))

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == [real]
    assert index.candidate_paths == [real]
    _assert_one_candidate_query(index, "task")


async def test_lookup_prefers_file_language_to_chunk_language_and_suffix(index):
    code = "<?php namespace Lib; class Task {}"
    await _index_php(index, _write(index, "Real.php", code))
    await _index_php(index, _write(index, "Stale.php", code))
    index.execute_query(
        "UPDATE files SET language = 'python' WHERE path = ?", ["Stale.php"]
    )

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == ["Real.php"]
    assert index.candidate_paths == ["Real.php"]
    _assert_one_candidate_query(index, "task")


@pytest.mark.parametrize(
    ("name", "duplicate"),
    [
        pytest.param("Lib\\Task", "namespace Lib; class Task {}", id="plain"),
        pytest.param(
            "Lib\\Task",
            "namespace Lib;\n\nuse A\\B;\nuse A\\C;\n\nclass Task {}",
            id="merged-imports",
        ),
        pytest.param("Lib\\Task", "namespace Lib { class Task {} }", id="braced"),
        pytest.param("Task", "class Task {}", id="global"),
        pytest.param(
            "Task",
            "namespace Lib { class Other {} }\nnamespace { class Task {} }",
            id="braced-global",
        ),
        pytest.param(
            "Lib\\Task", f"namespace Lib;\nclass /* {'word ' * 400}*/ Task {{}}",
            id="split-class",
        ),
        pytest.param(
            "Lib\\Task",
            f"namespace /* {'word ' * 400}*/ Lib;\nclass Task {{}}",
            id="split-namespace",
        ),
        pytest.param(
            "Lib\\Task",
            "namespace Lib;\nclass Other {}\nclass Task {}",
            id="merged-types",
        ),
        pytest.param("Lib\\Task", "namespace liB; class taSK {}", id="ascii-case"),
        pytest.param(
            "Lib\\Sub\\Task", "namespace /* x */ Lib\\ /* y */ Sub; class Task {}",
            id="namespace-comments",
        ),
    ],
)
async def test_unreadable_indexed_duplicate_blocks_live_match(
    index, monkeypatch, name, duplicate
):
    namespace, _, short_name = name.rpartition("\\")
    header = f"namespace {namespace}; " if namespace else ""
    real = _write(index, "src/Real.php", f"<?php {header}class {short_name} {{}}")
    suspect = _write(index, "other/Dup.php", f"<?php {duplicate}")
    await _index_php(index, real)
    await _index_php(index, suspect)
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), [name], "src/"
    )

    assert result == []
    assert index.candidate_paths == ["other/Dup.php", "src/Real.php"]
    assert len(index.candidate_queries) == 1
    assert index.unreadable_queries == [[["other/Dup.php"]]]


@pytest.mark.parametrize("method", ["resolve", "stat"])
async def test_candidate_metadata_permission_failure_blocks_match(
    index, monkeypatch, method
):
    code = "<?php namespace Lib; class Task {}"
    real = _write(index, "Real.php", code)
    suspect = _write(index, "Dup.php", code)
    await _index_php(index, real)
    await _index_php(index, suspect)
    target = suspect if method == "resolve" else suspect.resolve()
    original = getattr(Path, method)

    def deny(path: Path, *args: Any, **kwargs: Any) -> Any:
        """Deny only the selected filesystem operation."""
        if path == target:
            raise PermissionError("Candidate metadata is not accessible")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, deny)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == []
    assert index.unreadable_queries == [[["Dup.php"]]]


async def test_outside_candidate_with_inaccessible_target_does_not_block(
    index, tmp_path, monkeypatch
):
    code = "<?php namespace Lib; class Task {}"
    await _index_php(index, _write(index, "Real.php", code))
    suspect = _write(index, "Link.php", code)
    await _index_php(index, suspect)
    outside = tmp_path / "private" / "Task.php"
    outside.parent.mkdir()
    outside.write_text(code, encoding="utf-8")
    suspect.unlink()
    suspect.symlink_to(outside)
    resolve = Path.resolve

    def resolve_inaccessible(path: Path, strict: bool = False) -> Path:
        """Deny strict resolution only for the link to the inaccessible target."""
        if path == suspect and strict:
            raise PermissionError("Cannot search the target directory")
        return resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_inaccessible)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == ["Real.php"]
    assert index.candidate_paths == ["Link.php", "Real.php"]
    _assert_one_candidate_query(index, "task")


async def test_unreadable_candidate_blocks_only_the_matching_request(index, monkeypatch):
    task = _write(index, "Task.php", "<?php namespace Lib; class Task {}")
    other = _write(index, "Other.php", "<?php namespace Lib; class Other {}")
    suspect = _write(index, "Dup.php", "<?php namespace Lib; class Task {}")
    await _index_php(index, task)
    await _index_php(index, other)
    await _index_php(index, suspect)
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query,
        index.get_base_directory(),
        ["Lib\\Task", "Lib\\Other"],
        None,
    )

    assert result == ["Other.php"]


@pytest.mark.parametrize(
    "suspect_code",
    [
        pytest.param("namespace M; class Task {}", id="different-namespace"),
        pytest.param("class Task {}", id="global"),
        pytest.param(
            "namespace Lib; class Other { const NOTE = 'class Task {}'; }",
            id="string-not-type",
        ),
        pytest.param("namespace Lib; class Task_part1 {}", id="literal-split-suffix"),
    ],
)
async def test_unreadable_unrelated_candidate_does_not_block(
    index, monkeypatch, suspect_code
):
    real = _write(index, "Real.php", "<?php namespace Lib; class Task {}")
    suspect = _write(index, "Other.php", f"<?php {suspect_code}")
    await _index_php(index, real)
    await _index_php(index, suspect)
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == ["Real.php"]
    assert index.candidate_paths == ["Other.php", "Real.php"]
    assert index.unreadable_queries == [[["Other.php"]]]


def _class_chunks(index: ObservedIndex, path: str) -> list[dict[str, Any]]:
    """Retrieve stored fragments to verify the parser produced the intended fixture."""
    return index.execute_query(
        """
        SELECT c.symbol, c.code FROM chunks c JOIN files f ON f.id = c.file_id
        WHERE f.path = ? AND c.chunk_type = 'class'
        """,
        [path],
    )


@pytest.mark.parametrize(
    ("declared", "requested", "found"),
    [
        pytest.param("Report_part1", "Report", False, id="not-a-split-suffix"),
        pytest.param("Report_part1", "Report_part1", True, id="literal-suffix"),
        pytest.param("Report", "Report", True, id="split-report"),
    ],
)
async def test_readable_report_uses_its_declared_name(
    index, resolver, declared, requested, found
):
    _write(index, "main.php", f"<?php use N\\{requested};")
    methods = ""
    if declared == "Report":
        methods = "".join(
            f"    public function m{n}(): int {{ return {n}; }}\n" for n in range(90)
        )
    code = f"<?php namespace N;\nclass {declared} {{\n{methods}}}"
    target = _write(index, "A.php", code)
    await _index_php(index, target)
    if methods:
        assert any(
            row["symbol"].startswith("Report_part")
            and "class Report" not in row["code"]
            for row in _class_chunks(index, "A.php")
        )

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == ({"A.php"} if found else set())
    _assert_one_candidate_query(index, requested.lower())


async def test_braced_namespaces_do_not_share_types(index, resolver):
    _write(index, "main.php", "<?php use A\\Y;")
    code = "<?php namespace A { class X {} } namespace B { class Y {} }"
    target = _write(index, "A.php", code)
    await _index_php(index, target)

    result = await _imports(index, resolver, "main.php")

    assert result == ([], [])
    _assert_one_candidate_query(index, "y")
    assert index.candidate_paths == ["A.php"]


@pytest.mark.parametrize("uses", [r"use A\{B as C, D};", r"use A\B, A\D;"])
async def test_grouped_and_comma_imports_find_both_classes(index, resolver, uses):
    _write(index, "main.php", f"<?php {uses}")
    for name in ("B", "D"):
        code = f"<?php namespace A; class {name} {{}}"
        await _index_php(index, _write(index, f"{name}.php", code))

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"B.php", "D.php"}
    _assert_one_candidate_query(index, "b|d")


@pytest.mark.parametrize("name", ["A", "B"])
async def test_either_merged_class_can_be_imported_alone(index, resolver, name):
    _write(index, "main.php", f"<?php use N\\{name};")
    code = "<?php namespace N; class A {} class B {}"
    await _index_php(index, _write(index, "Types.php", code))
    (merged,) = _class_chunks(index, "Types.php")
    assert "class A {} class B {}" in merged["code"]

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"Types.php"}
    _assert_one_candidate_query(index, name.lower())


@pytest.mark.parametrize(
    ("first_kind", "second_kind"),
    [
        pytest.param("class", "class", id="merged-classes"),
        pytest.param("interface", "interface", id="merged-interfaces"),
        pytest.param("trait", "trait", id="merged-traits"),
        pytest.param("enum", "enum", id="merged-enums"),
        pytest.param("class", "interface", id="interface-after-class"),
        pytest.param("class", "trait", id="trait-after-class"),
        pytest.param("class", "enum", id="enum-after-class"),
    ],
)
async def test_second_type_in_readable_file_is_found(
    index, resolver, first_kind, second_kind
):
    _write(index, "main.php", "<?php use N\\Task;")
    first = f"{first_kind} First {{}}"
    second = f"{second_kind} Task {{}}"
    declarations = f"{first}\n{second}"
    code = f"<?php namespace N;\n{declarations}"
    await _index_php(index, _write(index, "Types.php", code))
    rows = [
        (chunk["chunk_type"], chunk["code"])
        for chunk in _fetch_import_chunks("Types.php", index, 0.3)
        if chunk["chunk_type"] in {"class", "interface", "trait", "enum"}
    ]
    if first_kind == second_kind:
        (merged,) = rows
        assert merged[0] == first_kind
        assert declarations in merged[1]
    else:
        assert rows == [(first_kind, first), (second_kind, second)]

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"Types.php"}
    _assert_one_candidate_query(index, "task")


@pytest.mark.parametrize(
    ("opening", "closing"),
    [
        pytest.param("function load() {\n", "}", id="function"),
        pytest.param(
            "function load() {\n"
            + "".join(f"    $v{i} = compute({i});\n" for i in range(300)),
            "}",
            id="long-function",
        ),
        pytest.param("$f = function () {\n", "};", id="closure"),
        pytest.param("class A { function m() {\n", "} }", id="method"),
        pytest.param("if (!class_exists('N\\Task')) {\n", "}", id="if"),
    ],
)
async def test_index_finds_class_declared_inside_a_body(
    index, resolver, opening, closing
):
    _write(index, "main.php", "<?php use N\\Task;")
    code = (
        f"<?php\nnamespace N;\n{opening}"
        f"    class Task {{ public $x = 1; }}\n{closing}\n"
    )
    await _index_php(index, _write(index, "A.php", code))
    assert any("class Task {" in row["code"] for row in _class_chunks(index, "A.php"))

    today, new = await _imports(index, resolver, "main.php")

    assert today == []
    assert set(new) == {"A.php"}
    _assert_one_candidate_query(index, "task")


@pytest.mark.parametrize(
    ("small_type", "expected"),
    [("", ["Real.php", "Small.php"]), ("\nclass Other {}", ["Real.php"])],
    ids=["split-only", "next-to-small-type"],
)
async def test_unreadable_split_type_preserves_literal_suffix(
    index, monkeypatch, small_type, expected
):
    real = _write(index, "Real.php", "<?php namespace Lib; class Task {}")
    small = _write(index, "Small.php", "<?php namespace Lib; class Other {}")
    methods = "".join(
        f"    public function m{number}(): int {{ return {number}; }}\n"
        for number in range(90)
    )
    suspect = _write(
        index,
        "Suspect.php",
        f"<?php namespace Lib;\nclass Task_part1 {{\n{methods}}}{small_type}",
    )
    await _index_php(index, real)
    await _index_php(index, small)
    await _index_php(index, suspect)
    assert any(
        row["symbol"].startswith("Task_part1_part")
        and "class Task_part1" not in row["code"]
        for row in _class_chunks(index, "Suspect.php")
    )
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query,
        index.get_base_directory(),
        ["Lib\\Task", "Lib\\Other"],
        None,
    )

    assert result == expected
    assert index.unreadable_queries == [[["Suspect.php"]]]


@pytest.mark.parametrize(
    ("opening", "closing"),
    [("/*", "*/"), ("const NOTE = '", "';")],
    ids=["block-comment", "string"],
)
async def test_unreadable_split_prose_does_not_declare_a_type(
    index, monkeypatch, opening, closing
):
    real = _write(index, "Real.php", "<?php namespace Lib; class Task {}")
    before = "".join(f"// This is line {number} of the note.\n" for number in range(100))
    after = "".join(
        f"// This is line {number} of the note.\n" for number in range(100, 200)
    )
    suspect = _write(
        index,
        "Prose.php",
        f"<?php namespace Lib;\nclass Other {{\n"
        f"{opening}\n{before}class Task {{}}\n{after}{closing}\n}}",
    )
    await _index_php(index, real)
    await _index_php(index, suspect)
    assert any(
        declaration.full_name == "Task"
        for row in _class_chunks(index, "Prose.php")
        for declaration in declarations_from_source(f"<?php {row['code']}".encode())
    )
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == ["Real.php"]
    assert index.unreadable_queries == [[["Prose.php"]]]


async def test_unreadable_merged_chunk_blocks_its_second_type(index, monkeypatch):
    real = _write(index, "Real.php", "<?php namespace Lib; class Task {}")
    suspect = _write(
        index, "Merged.php", "<?php namespace Lib;\nclass Earlier {}\nclass Task {}"
    )
    await _index_php(index, real)
    await _index_php(index, suspect)
    (merged,) = _class_chunks(index, "Merged.php")
    assert "class Earlier {}\nclass Task {}" in merged["code"]
    _deny_candidate_read(monkeypatch, suspect)

    result = find_indexed_php_imports(
        index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
    )

    assert result == []
    assert index.unreadable_queries == [[["Merged.php"]]]


async def test_unreadable_query_failure_returns_no_matches(index, monkeypatch):
    real = _write(index, "Real.php", "<?php namespace Lib; class Task {}")
    suspect = _write(index, "Other.php", "<?php namespace M; class Task {}")
    await _index_php(index, real)
    await _index_php(index, suspect)
    _deny_candidate_read(monkeypatch, suspect)
    index.fail_unreadable_query = True
    messages = io.StringIO()
    sink = logger.add(messages, level="WARNING")
    try:
        result = find_indexed_php_imports(
            index.execute_query, index.get_base_directory(), ["Lib\\Task"], None
        )
    finally:
        logger.remove(sink)

    assert result == []
    assert len(index.candidate_queries) == 1
    assert index.unreadable_queries == [[["Other.php"]]]
    assert messages.getvalue().count("Indexed PHP import lookup failed:") == 1


async def test_two_index_rows_for_one_real_file_are_not_ambiguous(index, resolver):
    _write(index, "main.php", "<?php use Lib\\Task;")
    code = "<?php namespace Lib; class Task {}"
    _seed(index, "src/Actual.php", code)
    _seed(index, "alias/Task.php", code)
    alias = index.get_base_directory() / "alias/Task.php"
    alias.unlink()
    alias.symlink_to(index.get_base_directory() / "src/Actual.php")

    result = await _imports(index, resolver, "main.php", path_filter="alias/")

    assert result == ([], ["alias/Task.php"])


@pytest.mark.parametrize("reverse", [False, True])
async def test_today_wins_across_files_in_cold_and_warm_cache(index, resolver, reverse):
    _composer(index)
    _write(index, "class.php", "<?php use Psr\\{Task};\nuse Lib\\Other;")
    _write(index, "include.php", "<?php require __DIR__ . '/legacy.php';")
    for path, code in (
        ("psr/Task.php", "<?php namespace Psr; class Task {}"),
        ("Other.php", "<?php namespace Lib; class Other {}"),
        ("legacy.php", "<?php class Legacy {}"),
    ):
        await _index_php(index, _write(index, path, code))
    sources = ("include.php", "class.php") if reverse else ("class.php", "include.php")

    cold = await _imports(index, resolver, *sources, limit=1)
    warm = await _imports(index, resolver, *sources, limit=1)

    assert cold == warm
    today, new = cold
    assert set(today) == {"legacy.php"}
    assert new == []
    assert index.candidate_queries == []


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (("a.module", "b.php"), "psr/A.php"),
        (("b.php", "a.module"), "psr/B.php"),
    ],
)
async def test_first_composer_source_wins_at_limit_outside_project(
    index, resolver, tmp_path, monkeypatch, sources, expected
):
    _composer(index)
    _write(index, "a.module", "<?php use Psr\\A;")
    _write(index, "b.php", "<?php use Psr\\B;")
    for name in ("A", "B"):
        code = f"<?php namespace Psr; class {name} {{}}"
        await _index_php(index, _write(index, f"psr/{name}.php", code))
    monkeypatch.chdir(tmp_path)

    today, new = await _imports(index, resolver, *sources, limit=1)

    assert set(today) == {expected}
    assert new == []


@pytest.mark.parametrize("second_class", ["Other", "Task"], ids=["different", "same"])
async def test_resolver_keeps_imports_separate_across_project_roots(
    resolver, tmp_path, second_class
):
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_target = first_root / "src/Task.php"
    second_target = second_root / "lib" / f"{second_class}.php"
    first_code = "<?php use Psr\\Task;"
    second_code = f"<?php use Psr\\{second_class};"
    for root, target, code in (
        (first_root, first_target, first_code),
        (second_root, second_target, second_code),
    ):
        target.parent.mkdir(parents=True)
        target.write_text(
            f"<?php namespace Psr; class {target.stem} {{}}", encoding="utf-8"
        )
        (root / "main.php").write_text(code, encoding="utf-8")
        (root / "composer.json").write_text(
            json.dumps({"autoload": {"psr-4": {"Psr\\": target.parent.name}}}),
            encoding="utf-8",
        )

    first = await resolver.resolve_imports("main.php", first_code, first_root)
    second = await resolver.resolve_imports("main.php", second_code, second_root)

    assert first == [first_target.resolve()]
    assert second == [second_target.resolve()]


async def test_resolver_keeps_same_source_separate_across_nested_roots(
    resolver, tmp_path
):
    root = tmp_path / "repo"
    nested = root / "pkg"
    source = nested / "src/main.php"
    source.parent.mkdir(parents=True)
    code = "<?php require 'dep.php';"
    source.write_text(code, encoding="utf-8")
    outer_target = root / "dep.php"
    inner_target = nested / "dep.php"
    outer_target.write_text("<?php", encoding="utf-8")
    inner_target.write_text("<?php", encoding="utf-8")

    outer = await resolver.resolve_imports("pkg/src/main.php", code, root)
    inner = await resolver.resolve_imports("src/main.php", code, nested)

    assert outer == [outer_target.resolve()]
    assert inner == [inner_target.resolve()]


async def test_resolver_finds_elixir_sibling_app_with_relative_root(
    resolver, tmp_path, monkeypatch
):
    root = tmp_path / "repo"
    target = root / "apps/core/lib/core/helper.ex"
    target.parent.mkdir(parents=True)
    target.write_text("defmodule Core.Helper do end", encoding="utf-8")
    source = "apps/web/lib/web/controller.ex"
    code = "import Core.Helper"
    (root / source).parent.mkdir(parents=True)
    (root / source).write_text(code, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = await resolver.resolve_imports(source, code, Path("repo"))

    assert result == [target.resolve()]


async def test_composer_new_precedes_index_miss_with_or_without_warm_cache(
    index, resolver
):
    _composer(index)
    _write(index, "main.php", "<?php use Lib\\Other;\nuse Psr\\{Task};")
    task = _write(index, "psr/Task.php", "<?php namespace Psr; class Task {}")
    other = _write(index, "Other.php", "<?php namespace Lib; class Other {}")
    await _index_php(index, task)
    await _index_php(index, other)

    cold = await _imports(index, resolver, "main.php", limit=1)
    warm = await _imports(index, resolver, "main.php", limit=1)

    assert cold == warm
    today, new = cold
    assert today == []
    assert set(new) == {"psr/Task.php"}
    assert index.candidate_queries == []


@pytest.mark.parametrize("stored", ["indexed", "chunkless", "unindexed"])
async def test_composer_hit_spends_last_slot_even_without_chunks(
    index, resolver, stored
):
    _composer(index)
    _write(index, "main.php", "<?php use Psr\\Task;\nuse Lib\\Other;")
    other = _write(index, "Other.php", "<?php namespace Lib; class Other {}")
    await _index_php(index, other)
    task = _write(index, "psr/Task.php", "<?php namespace Psr; class Task {}")
    if stored == "indexed":
        await _index_php(index, task)
    elif stored == "chunkless":
        index.insert_file(File(FilePath("psr/Task.php"), 1.0, Language.PHP, 34))

    today, new = await _imports(index, resolver, "main.php", limit=1)

    assert set(today) == ({"psr/Task.php"} if stored == "indexed" else set())
    assert new == []
    assert index.candidate_queries == []


async def test_filtered_composer_hit_is_not_a_miss_and_costs_no_slot(index, resolver):
    _composer(index)
    _write(index, "main.php", "<?php use Psr\\Task;\nuse Lib\\Other;")
    _write(index, "psr/Task.php", "<?php namespace Psr; class Task {}")
    task = _write(index, "src/Unchosen.php", "<?php namespace Psr; class Task {}")
    other = _write(index, "src/Other.php", "<?php namespace Lib; class Other {}")
    await _index_php(index, task)
    await _index_php(index, other)

    today, new = await _imports(index, resolver, "main.php", limit=1, path_filter="src")

    assert today == []
    assert set(new) == {"src/Other.php"}
    _assert_one_candidate_query(index, "other")


async def test_composer_names_are_not_queried_when_missed_in_another_package(
    index, resolver
):
    _composer(index)
    _write(index, "root.php", "<?php use Psr\\Task;")
    _write(index, "isolated/composer.json", "{}")
    _write(index, "isolated/entry.php", "<?php use psr\\task;\nuse Lib\\Other;")
    _write(index, "psr/Task.php", "<?php namespace Psr; class Task {}")
    task = _write(index, "src/Task.php", "<?php namespace Psr; class Task {}")
    other = _write(index, "src/Other.php", "<?php namespace Lib; class Other {}")
    await _index_php(index, task)
    await _index_php(index, other)

    today, new = await _imports(
        index, resolver, "isolated/entry.php", "root.php", path_filter="src"
    )

    assert today == []
    assert set(new) == {"src/Other.php"}
    _assert_one_candidate_query(index, "other")


async def test_two_sources_share_one_batched_query_and_distinct_path_limit(
    index, resolver
):
    _write(index, "first.php", "<?php use Lib\\First;\nuse Lib\\AlsoFirst;")
    _write(index, "second.php", "<?php use Lib\\Second;\nuse Lib\\Third;")
    for path, code in (
        ("z.php", "<?php namespace Lib; class First {} class AlsoFirst {}"),
        ("b.php", "<?php namespace Lib; class Second {}"),
        ("a.php", "<?php namespace Lib; class Third {}"),
    ):
        await _index_php(index, _write(index, path, code))

    today, new = await _imports(index, resolver, "first.php", "second.php", limit=2)

    assert today == []
    assert list(dict.fromkeys(new)) == ["z.php", "b.php"]
    _assert_one_candidate_query(index, "first|alsofirst|second|third")


async def test_candidate_query_failure_preserves_today_hits(index, resolver):
    _write(index, "main.php", "<?php require './old.php';\nuse Lib\\Task;")
    _seed(index, "old.php", "<?php class Old {}")
    _seed(index, "new.php", "<?php namespace Lib; class Task {}")
    index.fail_query = True
    messages = io.StringIO()
    sink = logger.add(messages, level="WARNING")
    try:
        result = await _imports(index, resolver, "main.php")
    finally:
        logger.remove(sink)

    assert result == (["old.php"], [])
    assert messages.getvalue().count("Indexed PHP import lookup failed:") == 1
    assert len(index.candidate_queries) == 1


async def test_incomplete_use_statement_cannot_supply_a_missed_name(index, resolver):
    _write(index, "main.php", "<?php use Lib\\Task")
    _seed(index, "new.php", "<?php namespace Lib; class Task {}")

    result = await _imports(index, resolver, "main.php")

    assert result == ([], [])
    assert index.candidate_queries == []


@pytest.mark.parametrize("fill_limit", [False, True], ids=["spare-slot", "full"])
async def test_no_carrier_means_no_index_lookup(index, resolver, fill_limit):
    code = "<?php use Lib\\Task;"
    expected = []
    if fill_limit:
        code += "\nrequire './Today.php';"
        _seed(index, "Today.php", "<?php class Today {}")
        expected = ["Today.php"]
    _write(index, "main.php", code)
    _seed(index, "new.php", "<?php namespace Lib; class Task {}")

    result = await resolve_and_fetch_imports(
        [{"file_path": "main.php"}],
        resolver,
        _services(index),
        ResearchConfig(import_resolution_max_files=1),
    )

    assert _paths(result) == expected
    assert index.candidate_queries == []


async def test_provider_without_query_support_leaves_misses_unresolved(
    index, resolver, monkeypatch
):
    _write(index, "main.php", "<?php use Lib\\Task;")
    monkeypatch.chdir(index.get_base_directory())
    state = ImportResolutionState()

    result = await resolve_and_fetch_imports(
        [{"file_path": "main.php"}],
        resolver,
        _services(_TransientProvider()),
        ResearchConfig(),
        import_state=state,
    )

    assert result == state.extra_chunks() == []


async def test_today_imports_can_exceed_the_shared_limit(index, resolver):
    depth_source = _seed(index, "Main.php", "<?php require './Depth.php';")
    gap_source = _seed(index, "Gap.php", "<?php require './GapToday.php';")
    _seed(index, "Depth.php", "<?php class Depth {}")
    _seed(index, "GapToday.php", "<?php class GapToday {}")
    services = _services(index)
    config = ResearchConfig(import_resolution_max_files=1)
    state = ImportResolutionState()

    depth = await resolve_and_fetch_imports(
        [depth_source], resolver, services, config, import_state=state
    )
    gap = await resolve_and_fetch_imports(
        [gap_source], resolver, services, config, import_state=state
    )

    assert _paths(depth) == ["Depth.php"]
    assert _paths(gap) == ["GapToday.php"]
    assert state.extra_chunks() == []


async def test_unindexed_composer_hit_retries_in_first_success_order(index, resolver):
    _composer(index)
    source = _seed(
        index, "Main.php", "<?php use Psr\\{First, Second};\nuse Lib\\Unrelated;"
    )
    first_code = "<?php namespace Psr; class First {}"
    _write(index, "psr/First.php", first_code)
    _seed(index, "psr/Second.php", "<?php namespace Psr; class Second {}")
    services = _services(index)
    config = ResearchConfig(import_resolution_max_files=2)
    state = ImportResolutionState()

    depth = await resolve_and_fetch_imports(
        [source], resolver, services, config, import_state=state
    )
    assert depth == []
    assert _paths(state.extra_chunks()) == ["psr/Second.php"]
    _seed(index, "psr/First.php", first_code)

    gap = await resolve_and_fetch_imports(
        [source], resolver, services, config, import_state=state
    )

    assert gap == []
    assert _paths(state.extra_chunks()) == ["psr/Second.php", "psr/First.php"]
    assert index.candidate_queries == []


@pytest.mark.parametrize(
    ("revision", "expected"),
    [
        pytest.param("class Other {} // class Task {}", [], id="different-declaration"),
        pytest.param("class Task {}", ["A.php"], id="same-declaration"),
    ],
)
async def test_index_hit_without_chunks_is_revalidated_in_gap(
    index, resolver, monkeypatch, revision, expected
):
    source = _seed(index, "Main.php", "<?php use Lib\\Task;")
    _seed(index, "A.php", "<?php namespace Lib; class Task {}")
    services = _services(index)
    config = ResearchConfig(import_resolution_max_files=1)
    state = ImportResolutionState()
    get_file = index.get_file_by_path

    def remove_before_fetch(path: str, as_model: bool = False) -> dict | File | None:
        """Simulate a watcher removing the verified candidate before it is fetched."""
        if path == "A.php":
            index.delete_file_completely(path)
        return get_file(path, as_model)

    with monkeypatch.context() as during_depth:
        during_depth.setattr(index, "get_file_by_path", remove_before_fetch)
        await resolve_and_fetch_imports(
            [source], resolver, services, config, import_state=state
        )
    assert get_file("A.php") is None
    assert state.extra_chunks() == []
    _seed(index, "A.php", f"<?php namespace Lib; {revision}")

    await resolve_and_fetch_imports(
        [source], resolver, services, config, import_state=state
    )

    assert _paths(state.extra_chunks()) == expected
    assert index.candidate_paths == ["A.php", "A.php"]


async def test_invalid_filter_raises_without_any_sources(index, resolver):
    with pytest.raises(ValueError, match="Path filter contains forbidden pattern"):
        await _imports(index, resolver, path_filter="../outside")


def test_path_order_is_independent_of_python_hash_seed(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    db_path = tmp_path / "index.db"
    db = DuckDBProvider(db_path, base_directory=root)
    db.connect()
    try:
        _write(db, "first.php", "<?php require './z.php';\nrequire './a.php';")
        _write(db, "second.php", "<?php require './m.php';\nrequire './b.php';")
        for path in ("a.php", "b.php", "m.php", "z.php"):
            _seed(db, path, "<?php class Target {}")
    finally:
        db.disconnect()
    script = """
import asyncio, json, sys
from pathlib import Path
from types import SimpleNamespace
from chunkhound.core.config.research_config import ResearchConfig
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.services.research.shared.import_resolver import ImportResolverService
from chunkhound.services.research.shared.import_resolution_helper import (
    ImportResolutionState,
    resolve_and_fetch_imports,
)

db = DuckDBProvider(Path(sys.argv[1]), base_directory=Path(sys.argv[2]))
db.connect()
try:
    result = asyncio.run(resolve_and_fetch_imports(
        [{"file_path": "first.php"}, {"file_path": "second.php"}],
        ImportResolverService(ParserFactory()), SimpleNamespace(provider=db),
        ResearchConfig(import_resolution_max_files=3),
        import_state=ImportResolutionState(),
    ))
    print(json.dumps([row["file_path"] for row in result]))
finally:
    db.disconnect()
"""

    outputs = [
        subprocess.run(
            [sys.executable, "-c", script, str(db_path), str(root)],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout
        for seed in ("1", "12")
    ]

    assert [json.loads(output) for output in outputs] == [
        ["z.php", "a.php", "m.php"]
    ] * 2


_GAP_QUERY = "locate the gap implementation"


class ResearchModels:
    """Provide deterministic model responses and keep the prompts for comparison."""

    name = "test"
    model = "test"
    synthesis_output_limit_policy = OutputLimitPolicy(True, 1000, OutputLimitMetadata())

    def __init__(self) -> None:
        self.with_gap = False
        self.fail_gap = False
        self.cancel_bfs_model = False
        self.gap_barrier: asyncio.Barrier | None = None
        self.before_gap: Callable[[], None] | None = None
        self.concurrency_calls = 0
        self.gap_prompts: list[str] = []
        self.prompts: list[str] = []
        self.token_sizes: dict[str, int] = {}

    def get_provider(self) -> ResearchModels:
        return self

    def get_utility_provider(self) -> ResearchModels:
        return self

    def get_synthesis_provider(self) -> ResearchModels:
        return self

    def estimate_tokens(self, text: str) -> int:
        return self.token_sizes.get(text, max(1, len(text) // 4))

    def get_synthesis_concurrency(self) -> int:
        self.concurrency_calls += 1
        if self.fail_gap and self.concurrency_calls == 2:
            raise RuntimeError("utility model unavailable for gaps")
        return 2

    def supports_reranking(self) -> bool:
        return True

    async def embed_query(self, queries: list[str]) -> list[list[float]]:
        if queries == [_GAP_QUERY]:
            return [[1.0, 0.0, 0.0]]
        return []

    async def rerank(
        self, query: str, documents: list[str], top_k: int | None = None
    ) -> list[RerankResult]:
        return [
            RerankResult(i, 0.6 if "class Gap" in document else 0.1)
            for i, document in enumerate(documents)
        ][:top_k]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Provide distinct deterministic vectors for the supplied texts."""
        return [[1.0, float(i), 0.0] for i in range(len(texts))]

    async def complete_structured(
        self, *, prompt: str, json_schema: dict, **kwargs: Any
    ) -> dict:
        fields = json_schema["properties"]
        if "questions" in fields and self.cancel_bfs_model:
            raise asyncio.CancelledError
        if "queries" in fields:
            return {"queries": ["depth query with no matching embeddings"]}
        if "gaps" in fields:
            self.gap_prompts.append(prompt)
            if before_gap := self.before_gap:
                self.before_gap = None
                before_gap()
            if self.gap_barrier is not None:
                await self.gap_barrier.wait()
            return {
                "gaps": (
                    [{"query": _GAP_QUERY, "rationale": "missing", "confidence": 0.9}]
                    if self.with_gap
                    else []
                )
            }
        return {}

    async def complete(self, prompt: str, **kwargs: Any) -> LLMResponse:
        if "Complete Source Context:" in prompt:
            self.prompts.append(prompt)
            return LLMResponse(
                "The implementation is described in the sources. " * 4, 30, "test"
            )
        return LLMResponse("[]", 1, "test")


def _strategy(
    services: DatabaseServices,
    models: Any,
    resolver: ImportResolverService,
    mode: str,
    *,
    depth: bool = True,
    import_limit: int = 10,
) -> WideCoverageStrategy | ParallelExplorationStrategy:
    """Build the real exploration strategy with a deterministic model boundary."""
    config = ResearchConfig(
        depth_exploration_enabled=depth,
        import_resolution_max_files=import_limit,
        window_expansion_enabled=False,
    )
    wide = WideCoverageStrategy(models, models, services, config, resolver)
    if mode == "wide":
        return wide
    bfs = BFSExplorationStrategy(models, models, services, config)
    return ParallelExplorationStrategy(bfs, wide, FileReader(services), models)


def _seed_gap_search(
    index: ObservedIndex,
    models: ResearchModels,
    *,
    code: str = "<?php require './today.php';\nclass Gap {}",
    directory: str = "",
    decoy_code: str = "<?php class Decoy {}",
) -> None:
    """Give semantic search a gap source and a lower-scored result."""
    gap = _seed(index, (Path(directory) / "Gap.php").as_posix(), code)
    decoy = _seed(index, (Path(directory) / "Decoy.php").as_posix(), decoy_code)
    _seed(index, (Path(directory) / "today.php").as_posix(), "<?php class Today {}")
    index.insert_embeddings_batch(
        [
            {
                "chunk_id": chunk["id"],
                "provider": models.name,
                "model": models.model,
                "dims": 3,
                "embedding": vector,
            }
            for chunk, vector in [(gap, [1.0, 0.0, 0.0]), (decoy, [0.8, 0.6, 0.0])]
        ]
    )
    models.with_gap = True


def _constants(chunks: list[dict]) -> str:
    """Format the same constants context that synthesis receives."""
    return EvidenceLedger.from_chunks(chunks).get_constants_prompt_context()


async def _synthesize(
    services: DatabaseServices,
    models: Any,
    strategy: WideCoverageStrategy | ParallelExplorationStrategy,
    chunks: list[dict],
    files: dict[str, str],
) -> str:
    """Send the actual single-pass prompt to the recording model."""
    research = PluggableResearchService(services, models, models, strategy)
    return await research._synthesis_engine._single_pass_synthesis(
        chunks,
        files,
        ResearchContext(root_query="Where is the implementation?"),
        {"output_tokens": 1000},
        constants_context=_constants(chunks),
    )


def _source_sections(prompt: str) -> str:
    """Select source sections without comparing sorted citation numbers."""
    return prompt.split("Complete Source Context:\n", 1)[1].split(
        "\n\nProvide comprehensive analysis", 1
    )[0]


@pytest.mark.parametrize("mode", ["wide", "parallel"])
async def test_explore_and_prompt_preserve_today_selection(index, resolver, mode):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, mode)
    main = _seed(index, "Main.php", "<?php use Lib\\Task;", constant="TODAY_CONSTANT")
    _seed_gap_search(index, models)
    original = deepcopy(main)

    baseline, old_stats, old_files = await strategy.explore("question", [main], 0.5)
    await _synthesize(services, models, strategy, baseline, old_files)
    _seed(
        index,
        "A/Task.php",
        "<?php namespace Lib; class Task {}",
        constant="EXTRA_CONSTANT",
    )

    selected, stats, files = await strategy.explore("question", [main], 0.5)
    evidence = stats["import_evidence"]
    groups = [_single_group(files)]
    _, placed_chunks, placed_files = place_import_evidence(
        groups, selected, files, evidence, models.estimate_tokens
    )
    await _synthesize(services, models, strategy, placed_chunks, placed_files)

    assert _paths(baseline) == ["Main.php", "Gap.php", "today.php"]
    assert [chunk["rerank_score"] for chunk in baseline] == [0.9, 0.6, 0.3]
    assert selected == baseline
    assert main == original
    assert list(files.items()) == list(old_files.items())
    assert "import_evidence" not in old_stats
    assert list(evidence.contents) == ["A/Task.php"]
    assert _paths(evidence.chunks_by_path["A/Task.php"]) == ["A/Task.php"]
    assert _paths(placed_chunks) == [*_paths(baseline), "A/Task.php"]
    assert list(placed_files) == [*old_files, "A/Task.php"]
    assert stats["elbow_filter"] == old_stats["elbow_filter"]
    assert stats["chunks_after"] == 3
    assert stats["chunks_added"] == 2
    assert stats["files_read"] == 3
    phase_stats = stats if mode == "wide" else stats["wide"]
    old_phases = old_stats if mode == "wide" else old_stats["wide"]
    assert (
        phase_stats["gap"]["gap_queries"]
        == old_phases["gap"]["gap_queries"]
        == [_GAP_QUERY]
    )
    assert phase_stats["gap"]["gaps_filled"] == old_phases["gap"]["gaps_filled"] == 1
    assert phase_stats["depth"]["import_chunks_added"] == 1
    assert (
        phase_stats["gap"]["import_chunks_added"]
        == old_phases["gap"]["import_chunks_added"]
        == 1
    )
    assert models.gap_prompts[1] == models.gap_prompts[0]
    assert "TODAY_CONSTANT" in _constants(baseline)
    assert _constants(selected) == _constants(baseline)
    assert "constants" not in evidence.chunks_by_path["A/Task.php"][0]["metadata"]
    assert _source_sections(models.prompts[1]).split("\n\n### A/Task.php\n")[
        0
    ] == _source_sections(models.prompts[0])
    assert "### A/Task.php\n" in _source_sections(models.prompts[1])
    assert "class Task" in _source_sections(models.prompts[1])


async def test_cut_can_drop_a_chunk_that_returns_as_optional_evidence(index, resolver):
    models = ResearchModels()
    strategy = _strategy(_services(index, models), models, resolver, "wide")
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    middle = _seed(index, "Middle.php", "<?php class Middle {}", score=0.6)
    today = _seed(index, "Today.php", "<?php class Today {}", score=0.3)
    task = _seed(index, "Task.php", "<?php namespace Lib; class Task {}", score=0.3)
    initial = [main, middle, today, task]

    chunks, stats, files = await strategy.explore("question", initial, 0.5)

    assert stats["elbow_filter"]["filtered_count"] == 3
    assert chunks == [main, middle, today]
    assert _paths(chunks) == list(files) == ["Main.php", "Middle.php", "Today.php"]
    evidence = stats["import_evidence"]
    assert list(evidence.contents) == ["Task.php"]
    assert evidence.chunks_by_path["Task.php"][0]["id"] == task["id"]


async def test_gap_can_add_an_index_hit_when_depth_is_disabled(index, resolver):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, "wide", depth=False)
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    _seed_gap_search(index, models)
    _seed(index, "Task.php", "<?php namespace Lib; class Task {}")

    chunks, stats, files = await strategy.explore("question", [main], 0.5)

    assert "depth" not in stats
    assert stats["gap"]["import_chunks_added"] == 2
    assert _paths(chunks) == list(files) == ["Main.php", "Gap.php", "today.php"]
    assert list(stats["import_evidence"].contents) == ["Task.php"]


async def test_one_today_path_leaves_one_new_path_across_both_phases(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=2
    )
    _composer(index)
    main = _seed(index, "Main.php", "<?php require './today.php';\nuse Lib\\First;")
    _seed_gap_search(index, models, code="<?php use Psr\\{Second};\nclass Gap {}")
    _seed(index, "First.php", "<?php namespace Lib; class First {}")
    _seed(index, "psr/Second.php", "<?php namespace Psr; class Second {}")

    chunks, stats, files = await strategy.explore("question", [main], 0.5)

    assert _paths(chunks) == list(files) == ["Main.php", "Gap.php", "today.php"]
    assert list(stats["import_evidence"].contents) == ["First.php"]
    assert stats["depth"]["import_chunks_added"] == 2
    assert stats["gap"]["import_chunks_added"] == 1
    _assert_one_candidate_query(index, "first")


@pytest.mark.parametrize(
    ("indexed_at_depth", "expected_extra"),
    [
        pytest.param(False, [], id="empty-reservation"),
        pytest.param(True, ["psr/Task.php"], id="successful-depth-hit"),
    ],
)
async def test_gap_today_hit_replaces_only_an_empty_reservation(
    index, resolver, indexed_at_depth, expected_extra
):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    _composer(index)
    main = _seed(index, "Main.php", "<?php use Psr\\{Task};")
    _seed_gap_search(index, models, code="<?php require './psr/Task.php';\nclass Gap {}")
    code = "<?php namespace Psr; class Task {}"
    _write(index, "psr/Task.php", code)

    def index_task() -> None:
        """Make the Composer hit readable from the index."""
        _seed(index, "psr/Task.php", code)

    if indexed_at_depth:
        index_task()
    else:
        models.before_gap = index_task
    extra = []

    chunks, stats = await strategy.explore_raw(
        "question", [main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", "Gap.php", "psr/Task.php"]
    assert _paths(extra) == expected_extra
    assert stats["gap"]["import_chunks_added"] == 1
    assert stats["gap"]["total_chunks"] == 3


@pytest.mark.parametrize(
    ("remove_main", "gap_require", "expected_today", "expected_extra"),
    [
        pytest.param(False, "", [], [], id="same-today-path"),
        pytest.param(True, "", [], ["A.php"], id="today-path-not-reselected"),
        pytest.param(
            True,
            "require './C.php';",
            ["C.php"],
            ["A.php"],
            id="different-today-path",
        ),
    ],
)
async def test_full_limit_looks_up_only_previously_counted_today_paths(
    index, resolver, remove_main, gap_require, expected_today, expected_extra
):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(index, "Main.php", "<?php use Lib\\Spare;\nrequire './A.php';")
    _seed_gap_search(
        index,
        models,
        code=f"<?php use Lib\\Task;\nuse Lib\\Spare;\n{gap_require}\nclass Gap {{}}",
    )
    _seed(index, "A.php", "<?php namespace Lib; class Task {}")
    _seed(index, "B.php", "<?php namespace Lib; class Spare {}")
    _seed(index, "C.php", "<?php class Other {}")
    if remove_main:
        models.before_gap = (index.get_base_directory() / "Main.php").unlink
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", "A.php", "Gap.php", *expected_today]
    assert _paths(extra) == expected_extra
    if remove_main:
        _assert_one_candidate_query(index, "task|spare")
    else:
        assert index.candidate_queries == []


@pytest.mark.parametrize(
    "limit_first", [False, True], ids=["lookup-first", "limit-first"]
)
@pytest.mark.parametrize("composer", [False, True], ids=["index", "composer"])
async def test_full_gap_limit_reuses_today_paths_in_either_statement_order(
    index, resolver, limit_first, composer
):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    if composer:
        _composer(index)
        target = "psr/Task.php"
        namespace = "Psr"
        class_use = "use Psr\\{Task};"
    else:
        target = "A.php"
        namespace = "Lib"
        class_use = "use Lib\\Task;"
    main = _seed(index, "Main.php", f"<?php require './{target}';")
    _seed(index, target, f"<?php namespace {namespace}; class Task {{}}")
    _seed(index, "C.php", "<?php class Other {}")
    statements = [class_use, "require './C.php';"]
    if limit_first:
        statements.reverse()
    _seed_gap_search(
        index, models, code="<?php " + "\n".join(statements) + "\nclass Gap {}"
    )
    models.before_gap = (index.get_base_directory() / "Main.php").unlink
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", target, "Gap.php", "C.php"]
    assert _paths(extra) == [target]
    if composer:
        assert index.candidate_queries == []
    else:
        _assert_one_candidate_query(index, "task")


@pytest.mark.parametrize("composer", [False, True], ids=["index", "composer"])
async def test_full_gap_limit_only_reuses_counted_paths_from_a_later_source(
    index, resolver, composer
):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    if composer:
        _composer(index)
        target = "psr/Task.php"
        namespace = "Psr"
        class_use = "use Psr\\{Task};"
    else:
        target = "A.php"
        namespace = "Lib"
        class_use = "use Lib\\Task;"
    main = _seed(index, "Main.php", f"<?php require './{target}';")
    _seed(index, target, f"<?php namespace {namespace}; class Task {{}}")
    _seed(index, "Spare.php", "<?php namespace Lib; class Spare {}")
    _seed_gap_search(
        index,
        models,
        decoy_code=f"<?php {class_use}\nuse Lib\\Spare;\nclass Decoy {{}}",
    )
    models.before_gap = (index.get_base_directory() / "Main.php").unlink
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [main], 0.1, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", target, "Gap.php", "Decoy.php", "today.php"]
    assert _paths(extra) == [target]
    _assert_one_candidate_query(index, "spare" if composer else "task|spare")
    assert "Spare.php" in index.candidate_paths


async def test_gap_lookup_continues_after_overflow_uses_its_last_slot(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=2
    )
    main = _seed(index, "Main.php", "<?php require './A.php';\nrequire './today.php';")
    _seed(index, "A.php", "<?php namespace Lib; class Task {}")
    _seed(index, "C.php", "<?php class Other {}")
    _seed(index, "Overflow.php", "<?php class Overflow {}")
    _seed(index, "Beyond.php", "<?php class Beyond {}")
    _seed_gap_search(
        index,
        models,
        code=(
            "<?php require './today.php';\nrequire './C.php';\n"
            "require './Overflow.php';\nrequire './Beyond.php';\n"
            "use Lib\\Task;\nclass Gap {}"
        ),
    )
    models.before_gap = (index.get_base_directory() / "Main.php").unlink
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", "A.php", "today.php", "Gap.php", "C.php"]
    assert _paths(extra) == ["Overflow.php", "A.php"]
    _assert_one_candidate_query(index, "task")


async def test_lookup_only_composer_name_cannot_hide_an_earlier_miss(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(index, "Main.php", "<?php require './pkg/psr/Task.php';")
    shared = _seed(index, "Shared.php", "<?php use Psr\\Task;")
    _seed(index, "pkg/psr/Task.php", "<?php namespace Psr; class Task {}")
    _write(
        index,
        "pkg/composer.json",
        json.dumps({"autoload": {"psr-4": {"Psr\\": "psr"}}}),
    )
    _seed_gap_search(
        index,
        models,
        code="<?php require './today.php';\nuse Psr\\Task;\nclass Gap {}",
        directory="pkg",
    )
    models.before_gap = (index.get_base_directory() / "Main.php").unlink
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [shared, main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == [
        "Shared.php",
        "Main.php",
        "pkg/psr/Task.php",
        "pkg/Gap.php",
        "pkg/today.php",
    ]
    assert _paths(extra) == ["pkg/psr/Task.php"]
    _assert_one_candidate_query(index, "task")


async def test_full_gap_limit_does_not_resolve_later_source_without_a_reusable_path(
    index, resolver, monkeypatch
):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(index, "Main.php", "<?php class Main {}")
    _seed(index, "A.php", "<?php namespace Lib; class Task {}")
    _seed_gap_search(index, models, decoy_code="<?php use Lib\\Task;\nclass Decoy {}")
    resolved_sources: list[str] = []
    resolve = resolver.resolve_import_details

    async def record_source(
        file_path: str, content: str, base_dir: Path
    ) -> list[ImportResolution]:
        """Record sources while leaving import resolution active."""
        resolved_sources.append(file_path)
        return await resolve(file_path, content, base_dir)

    monkeypatch.setattr(resolver, "resolve_import_details", record_source)
    extra = []

    chunks, _ = await strategy.explore_raw(
        "question", [main], 0.1, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", "Gap.php", "Decoy.php", "today.php"]
    assert "Gap.php" in resolved_sources
    assert "Decoy.php" not in resolved_sources
    assert index.candidate_queries == []


async def test_full_gap_limit_recovers_a_counted_file_cut_by_elbow(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(index, "Main.php", "<?php require './A.php';", score=0.6)
    middle = _seed(index, "Middle.php", "<?php class Middle {}", score=0.6)
    task = _seed(index, "A.php", "<?php namespace Lib; class Task {}")
    _seed_gap_search(
        index,
        models,
        code="<?php require './today.php';\nuse Lib\\Task;\nclass Gap {}",
    )
    models.before_gap = (index.get_base_directory() / "Main.php").unlink

    chunks, stats, files = await strategy.explore("question", [main, middle], 0.5)

    assert stats["depth"]["import_chunks_added"] == 1
    assert stats["elbow_filter"]["original_count"] == 5
    assert stats["elbow_filter"]["method"] == "elbow"
    assert _paths(chunks) == ["Main.php", "Middle.php", "Gap.php"]
    assert "A.php" not in files
    evidence = stats["import_evidence"]
    assert list(evidence.contents) == ["A.php"]
    assert evidence.chunks_by_path["A.php"][0]["id"] == task["id"]


async def test_gap_overflow_keeps_the_rest_of_a_partly_selected_source(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=2
    )
    main = _seed(index, "Main.php", "<?php require './today.php';")
    _seed_gap_search(
        index,
        models,
        code=(
            "<?php require './today.php';\nrequire './Next.php';\n"
            "require './Overflow.php';\nrequire './Beyond.php';\nclass Gap {}"
        ),
    )
    _seed(index, "Next.php", "<?php class Next {}")
    _seed(index, "Overflow.php", "<?php class Overflow {}")
    _seed(index, "Beyond.php", "<?php class Beyond {}")
    extra = []

    chunks, stats = await strategy.explore_raw(
        "question", [main], 0.5, new_import_chunks=extra
    )

    assert _paths(chunks) == ["Main.php", "today.php", "Gap.php", "Next.php"]
    assert _paths(extra) == ["Overflow.php"]
    assert stats["gap"]["import_chunks_added"] == 3
    assert stats["gap"]["total_chunks"] == 5


async def test_rediscovered_source_cannot_spend_gap_overflow_or_move_elbow(
    index, resolver
):
    models = ResearchModels()
    models.with_gap = True
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(
        index,
        "Main.php",
        "<?php require './First.php';\nrequire './Skipped.php';",
        score=0.5,
    )
    gap = _seed(
        index, "Discovery.php", "<?php require './Extra.php';\nclass Discovery {}"
    )
    index.insert_embeddings_batch(
        [
            {
                "chunk_id": chunk["id"],
                "provider": models.name,
                "model": models.model,
                "dims": 3,
                "embedding": vector,
            }
            for chunk, vector in [(main, [1.0, 0.0, 0.0]), (gap, [0.8, 0.6, 0.0])]
        ]
    )
    _seed(index, "First.php", "<?php class First {}")
    _seed(index, "Skipped.php", "<?php class Skipped {}")
    _seed(index, "Extra.php", "<?php class Extra {}")

    chunks, stats, files = await strategy.explore("question", [main], 0.1)

    assert _paths(chunks) == list(files) == ["Main.php", "First.php", "Discovery.php"]
    assert [chunk["rerank_score"] for chunk in chunks] == [0.5, 0.3, 0.1]
    assert stats["elbow_filter"]["reason"] == "no_elbow_detected"
    assert stats["gap"]["chunks_added"] == 4
    assert list(stats["import_evidence"].contents) == ["Extra.php"]


async def test_filtered_gap_overflow_does_not_spend_its_slot(index, resolver):
    models = ResearchModels()
    strategy = _strategy(
        _services(index, models), models, resolver, "wide", import_limit=1
    )
    main = _seed(index, "src/Main.php", "<?php require './today.php';")
    _seed_gap_search(
        index,
        models,
        code=(
            "<?php require '../Excluded.php';\nrequire './today.php';\n"
            "require './Kept.php';\nclass Gap {}"
        ),
        directory="src",
    )
    _seed(index, "Excluded.php", "<?php class Excluded {}")
    _seed(index, "src/Kept.php", "<?php class Kept {}")

    chunks, stats, files = await strategy.explore(
        "question", [main], 0.5, path_filter="src"
    )

    assert _paths(chunks) == list(files) == [
        "src/Main.php",
        "src/Gap.php",
        "src/today.php",
    ]
    assert list(stats["import_evidence"].contents) == ["src/Kept.php"]


async def test_overlapping_calls_keep_depth_imports_when_gap_returns_early(
    index, resolver
):
    models = ResearchModels()
    models.gap_barrier = asyncio.Barrier(2)
    strategy = _strategy(_services(index, models), models, resolver, "parallel")
    first = _seed(index, "MainOne.php", "<?php use Lib\\One;")
    second = _seed(index, "MainTwo.php", "<?php use Lib\\Two;")
    _seed(index, "One.php", "<?php namespace Lib; class One {}")
    _seed(index, "Two.php", "<?php namespace Lib; class Two {}")

    left, right = await asyncio.wait_for(
        asyncio.gather(
            strategy.explore("first", [first], 0.5),
            strategy.explore("second", [second], 0.5),
        ),
        timeout=20,
    )

    assert _paths(left[0]) == list(left[2]) == ["MainOne.php"]
    assert list(left[1]["import_evidence"].contents) == ["One.php"]
    assert _paths(right[0]) == list(right[2]) == ["MainTwo.php"]
    assert list(right[1]["import_evidence"].contents) == ["Two.php"]
    assert left[1]["wide"]["gap"]["gaps_found"] == 0
    assert right[1]["wide"]["gap"]["gaps_found"] == 0


async def test_failed_wide_does_not_publish_its_depth_imports(index, resolver):
    models = ResearchModels()
    models.fail_gap = True
    strategy = _strategy(_services(index, models), models, resolver, "parallel")
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    _seed(index, "Task.php", "<?php namespace Lib; class Task {}")

    chunks, stats, files = await strategy.explore("question", [main], 0.5)

    _assert_one_candidate_query(index, "task")
    assert stats["wide"]["error"] == "utility model unavailable for gaps"
    assert "import_evidence" not in stats
    assert chunks == [main]
    assert list(files) == ["Main.php"]


async def test_failed_bfs_keeps_wide_depth_imports(index, resolver):
    models = ResearchModels()
    models.cancel_bfs_model = True
    strategy = _strategy(_services(index, models), models, resolver, "parallel")
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    _seed(index, "Task.php", "<?php namespace Lib; class Task {}")

    chunks, stats, files = await strategy.explore("question", [main], 0.5)

    assert "error" in stats["bfs"]
    assert _paths(chunks) == list(files) == ["Main.php"]
    assert list(stats["import_evidence"].contents) == ["Task.php"]


async def test_historical_diff_tail_is_unchanged_and_second_read_has_remaining_bytes(
    index, resolver
):
    models = ResearchModels()
    provider = _DiffResearchProvider(index)
    provider.transient_source_budget_bytes = 240
    strategy = _strategy(_services(provider, models), models, resolver, "wide")
    source = "<?php namespace Lib; use Lib\\Task; use Lib\\Extra; class Task {}"
    diff_text = "+" + "🎧" * 50 + " tail"
    diff = {
        "chunk_id": "diff-task",
        "file_path": "Task.php",
        "source_provenance": "transient",
        "content": diff_text,
        "start_line": 1,
        "end_line": 1,
        "rerank_score": 0.9,
    }
    _write(index, "Task.php", source)
    before = deepcopy(diff)

    baseline = await strategy.explore("question", [diff], 0.5)
    _seed(index, "Task.php", source)
    _seed(index, "Extra.php", "<?php\nnamespace Lib;\nclass Extra {}\n")
    chunks, stats, files = await strategy.explore("question", [diff], 0.5)

    assert _paths(chunks) == list(files) == ["Task.php"]
    assert diff == before
    assert files["Task.php"] == baseline[2]["Task.php"] == diff_text
    assert files["Task.php"].endswith(" tail")
    assert sum(len(text.encode()) for text in files.values()) <= 240
    assert "import_evidence" not in stats
    assert stats["files_read"] == 1


async def test_failed_second_read_leaves_first_selection_unchanged(index, resolver):
    models = ResearchModels()
    provider = _DiffResearchProvider(index)
    provider.transient_source_budget_bytes = 83
    strategy = _strategy(_services(provider, models), models, resolver, "wide")
    _write(index, "Main.php", "<?php use Lib\\Task;")
    main = {
        "id": "diff-main",
        "file_path": "Main.php",
        "source_provenance": "transient",
        "content": "🎧" * 20,
        "rerank_score": 0.9,
    }
    baseline = await strategy.explore("question", [main], 0.5)
    _seed(index, "Task.php", "<?php namespace Lib; class Task {}")
    messages = io.StringIO()
    sink = logger.add(messages, level="WARNING")
    try:
        chunks, stats, files = await strategy.explore("question", [main], 0.5)
    finally:
        logger.remove(sink)

    assert chunks == baseline[0]
    assert files == baseline[2] == {"Main.php": "🎧" * 20}
    assert "import_evidence" not in stats
    assert stats["files_read"] == 1
    assert "Could not read additional import evidence" in messages.getvalue()


def _single_group(files: dict[str, str]) -> ClusterGroup:
    """Make a single synthesis group for tests that do not exercise clustering."""
    return ClusterGroup(0, list(files), files, 100)


def _sized_hits(
    index: ObservedIndex, models: ResearchModels, prefix: str, sizes: list[int]
) -> list[dict]:
    """Assign exact token costs to synthesis text without long fixture files."""
    hits = []
    for i, size in enumerate(sizes):
        code = f"<?php class {prefix}{i} {{}}"
        hits.append(_seed(index, f"{prefix}{i}.php", code))
        models.token_sizes[f"# Lines 1-1\n{code}"] = size
    return hits


@pytest.mark.parametrize(
    ("selection", "candidate_sizes", "expected_groups"),
    [
        pytest.param([], [1], [], id="no-groups"),
        pytest.param([51_000], [1], [None], id="one-oversized-file"),
        pytest.param([14_999], [15_000], [0], id="just-under-30000"),
        pytest.param([15_000], [15_000], [None], id="30000-two-possible-groups"),
        pytest.param([36_000], [14_000], [0], id="50000-one-dominant-file"),
        pytest.param([36_000], [14_001], [None], id="above-50000-from-small-selection"),
        pytest.param(
            [30_000, 30_000], [2_000, 4_000, 1], [0, 1, None], id="ten-percent"
        ),
        pytest.param([30_000, 30_000], [6_001, 6_000], [None, 0], id="skip-over-limit"),
        pytest.param([50_000] * 10, [50_000], [None], id="all-groups-full"),
        pytest.param(
            [46_000] * 3, [3_000, 4_500, 4_000], [0, None, 1], id="smallest-and-ties"
        ),
        pytest.param(
            [48_000] * 2, [9_000, 1_000], [None, 0], id="skip-within-ten-percent"
        ),
        pytest.param([48_000] * 2, [2_001, 2_000], [None, 0], id="exact-group-ceiling"),
    ],
)
async def test_addition_respects_group_limit(
    index, selection, candidate_sizes, expected_groups
):
    models = ResearchModels()
    reader = FileReader(_services(index, models))
    chosen = _sized_hits(index, models, "Selected", selection)
    candidates = _sized_hits(index, models, "Candidate", candidate_sizes)
    baseline = await reader.read_files_with_budget(chosen, models)
    groups = [
        ClusterGroup(i, [path], {path: content}, 100 + i)
        for i, (path, content) in enumerate(baseline.items())
    ]
    evidence = await read_import_evidence(chosen, baseline, candidates, reader, models)
    assert evidence is not None
    originals = deepcopy((groups, chosen, baseline, evidence))

    result, chunks, files = place_import_evidence(
        groups, chosen, baseline, evidence, models.estimate_tokens
    )

    assert (groups, chosen, baseline, evidence) == originals
    assert chunks[: len(chosen)] == chosen
    assert list(files.items())[: len(baseline)] == list(baseline.items())
    expected = [
        hit["file_path"]
        for hit, group_id in zip(candidates, expected_groups)
        if group_id is not None
    ]
    assert _paths(chunks) == list(files) == [*_paths(chosen), *expected]
    for i, group in enumerate(result):
        assert group.file_paths == [
            *groups[i].file_paths,
            *(
                hit["file_path"]
                for hit, group_id in zip(candidates, expected_groups)
                if group_id == i
            ),
        ]
        assert list(group.files_content) == group.file_paths
        assert group.total_tokens == groups[i].total_tokens
    if not expected:
        assert result is groups
        assert chunks is chosen
        assert files is baseline


async def test_addition_copies_and_deduplicates_without_rereading_selected_files(
    index,
):
    models = ResearchModels()
    reader = FileReader(_services(index, models))
    main = _seed(index, "Main.php", "<?php class Main {}", constant="FIRST")
    candidate = _seed(index, "Task.php", "<?php class Task {}", constant="NEW")
    original_candidate = deepcopy(candidate)
    first_read = await reader.read_files_with_budget([main], models)
    _write(index, "Main.php", "<?php class Changed {}")
    duplicate_file = {**main, "id": "different-chunk", "content_hash": "different"}
    token = current_changed_sources.set({})
    try:
        evidence = await read_import_evidence(
            [main], first_read, [duplicate_file, candidate, candidate], reader, models
        )
        changes = current_changed_sources.get()
    finally:
        current_changed_sources.reset(token)

    assert evidence is not None
    assert list(evidence.contents) == ["Task.php"]
    (imported,) = evidence.chunks_by_path["Task.php"]
    _, chunks, files = place_import_evidence(
        [_single_group(first_read)],
        [main],
        first_read,
        evidence,
        models.estimate_tokens,
    )
    assert chunks[0] is main
    assert _paths(chunks) == list(files) == ["Main.php", "Task.php"]
    assert files["Main.php"] == first_read["Main.php"] == "<?php class Main {}"
    assert candidate == original_candidate
    assert imported is not candidate
    assert chunks[1] is not imported
    assert "constants" not in chunks[1]["metadata"]
    assert changes == {}


async def _explore_with_notes(
    services: DatabaseServices,
    models: ResearchModels,
    strategy: WideCoverageStrategy | ParallelExplorationStrategy,
    initial: list[dict],
) -> tuple[list[dict], dict[str, str], dict, dict]:
    """Capture the placed selection and the answer's normal drift notes."""
    token = current_changed_sources.set({})
    try:
        chunks, stats, files = await strategy.explore("question", initial, 0.5)
        if evidence := stats.get("import_evidence"):
            _, chunks, files = place_import_evidence(
                [_single_group(files)], chunks, files, evidence, models.estimate_tokens
            )
        answer = await _synthesize(services, models, strategy, chunks, files)
        return chunks, files, apply_changed_sources_note({"answer": answer}), stats
    finally:
        current_changed_sources.reset(token)


@pytest.mark.parametrize(
    "revision",
    [
        "deleted-after-lookup",
        "edited-after-lookup",
        "method-removed",
        "comment-added",
        "null-hash",
        "null-hash-shifted",
    ],
)
async def test_unverified_import_does_not_reach_synthesis(
    index, resolver, monkeypatch, revision
):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, "wide")
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    baseline = await _explore_with_notes(services, models, strategy, [main])
    code = "<?php namespace Lib; class Task { function run() { return 7; } }"
    imported = _seed(index, "A.php", code)
    target = index.get_base_directory() / "A.php"
    fetch = index.get_chunks_by_file_id

    def fetch_after_lookup(file_id: int, as_model: bool = False) -> list[dict | Chunk]:
        """Change the candidate after its live declaration has been verified."""
        rows = fetch(file_id, as_model)
        if file_id == imported["file_id"]:
            if revision == "deleted-after-lookup":
                target.unlink(missing_ok=True)
            else:
                _write(index, "A.php", code + " // edited")
        return rows

    if revision.endswith("-after-lookup"):
        monkeypatch.setattr(index, "get_chunks_by_file_id", fetch_after_lookup)
    elif revision == "method-removed":
        _write(index, "A.php", "<?php namespace Lib; class Task {}")
    elif revision == "comment-added":
        _write(index, "A.php", code + " // edited")
    else:
        index.execute_query(
            "UPDATE files SET content_hash = NULL WHERE path = ?", ["A.php"]
        )
        if revision == "null-hash-shifted":
            _write(index, "A.php", code.replace("<?php ", "<?php\n" + "\n" * 10))

    chunks, files, answer, stats = await _explore_with_notes(
        services, models, strategy, [main]
    )

    assert (chunks, files, answer) == baseline[:3]
    assert index.candidate_paths == ["A.php"]
    assert stats["depth"]["import_chunks_added"] == 1
    assert "import_evidence" not in stats
    assert "### A.php" not in models.prompts[-1]


async def test_changed_import_is_kept_only_when_already_selected(index, resolver):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, "wide")
    main_code = "<?php use Lib\\Task;"
    task_code = "<?php namespace Lib; class Task { function retired() {} }"
    main = _seed(index, "Main.php", main_code)
    _write(index, "Main.php", main_code + " // edited")
    baseline = await _explore_with_notes(services, models, strategy, [main])
    task = _seed(index, "A.php", task_code)
    target = _write(index, "A.php", "<?php namespace Lib; class Task {}")

    refused = await _explore_with_notes(services, models, strategy, [main])
    selected = await _explore_with_notes(services, models, strategy, [main, task])
    selected_prompt = models.prompts[-1]
    await _index_php(index, target)
    reindexed = await _explore_with_notes(services, models, strategy, [main])

    assert refused[:3] == baseline[:3]
    assert "Files changed since indexing: `Main.php`." in baseline[2]["answer"]
    assert "A.php" not in refused[2]["answer"]
    assert selected[1]["A.php"] == task_code
    assert "function retired()" in selected_prompt
    assert "Files changed since indexing: `A.php`, `Main.php`." in selected[2]["answer"]
    assert list(reindexed[1]) == ["Main.php", "A.php"]
    assert "function retired()" not in models.prompts[-1]
    assert reindexed[2]["metadata"]["warnings"] == baseline[2]["metadata"]["warnings"]


async def test_changed_import_does_not_displace_twenty_today_notes(index, resolver):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, "wide")
    initial = []
    for i in range(20):
        path = f"Z{i:02}.php"
        code = f"<?php use Lib\\Task; class Today{i} {{}}"
        initial.append(_seed(index, path, code))
        _write(index, path, code + " // changed")
    baseline = await _explore_with_notes(services, models, strategy, initial)
    code = "<?php namespace Lib; class Task {}"
    _seed(index, "A.php", code)
    _write(index, "A.php", code + " // changed")

    actual = await _explore_with_notes(services, models, strategy, initial)

    assert actual[:3] == baseline[:3]
    (warning,) = actual[2]["metadata"]["warnings"]
    assert all(f"`Z{i:02}.php`" in warning for i in range(20))
    assert "A.php" not in actual[2]["answer"]
    assert "import_evidence" not in actual[3]


@pytest.mark.parametrize("mode", ["wide", "parallel"])
async def test_explore_without_extra_imports_returns_the_first_read_objects(
    index, resolver, monkeypatch, mode
):
    models = ResearchModels()
    strategy = _strategy(_services(index, models), models, resolver, mode)
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    reads: list[tuple[list[dict], dict[str, str]]] = []
    original_read = FileReader.read_files_with_budget

    async def observe_read(reader, chunks, *args, **kwargs):
        """Record the objects at the real reader boundary."""
        files = await original_read(reader, chunks, *args, **kwargs)
        reads.append((chunks, files))
        return files

    monkeypatch.setattr(FileReader, "read_files_with_budget", observe_read)

    selected, stats, files = await strategy.explore("question", [main], 0.5)

    ((first_selection, first_files),) = reads
    assert selected is first_selection
    assert files is first_files
    assert selected[0] is main
    assert "import_evidence" not in stats


@pytest.mark.parametrize("role", ["imported", "selected"])
async def test_placement_sizes_real_php_as_rendered_in_the_prompt(
    index, resolver, role
):
    models = ResearchModels()
    services = _services(index, models)
    strategy = _strategy(services, models, resolver, "wide")
    reader = FileReader(services)
    main = _seed(index, "Main.php", "<?php use Lib\\Task;")
    code = (
        "<?php\nnamespace Lib;\nclass Task {\n"
        "    public function first() { return 'one'; }\n"
        "    public function second() { return 'two'; }\n}\n"
    )
    await _index_php(index, _write(index, "A.php", code))
    state = ImportResolutionState()
    await resolve_and_fetch_imports(
        [main], resolver, services, ResearchConfig(), import_state=state
    )
    imported = state.extra_chunks()
    small = _seed(index, "Small.php", "<?php class Small {}")
    if role == "selected":
        selected, pending = imported, [small]
    else:
        selected, pending = [small], imported
    files = await reader.read_files_with_budget(selected, models)
    evidence = await read_import_evidence(selected, files, pending, reader, models)
    assert evidence is not None
    measurements = []

    def estimate(text: str) -> int:
        """Capture the sections presented to the token estimator."""
        size = models.estimate_tokens(text)
        measurements.append((text, size))
        return size

    _, chunks, synthesis_files = place_import_evidence(
        [_single_group(files)], selected, files, evidence, estimate
    )
    await _synthesize(services, models, strategy, chunks, synthesis_files)

    source = _source_sections(models.prompts[-1]).split("### A.php\n", 1)[1]
    section = source.split("=" * 80 + "\n", 1)[1].split("\n" + "=" * 80, 1)[0]
    assert section.count("return 'one';") == 2
    assert section.count("return 'two';") == 2
    assert (section, models.estimate_tokens(section)) in measurements
    assert models.estimate_tokens(section) > models.estimate_tokens(code)


_RESEARCH_QUERY = "Where is the implementation?"
_IMPORT_CODE = "<?php namespace Lib; class Task { function optionalEvidence() {} }"
_IMPORT_TEXT = "optionalEvidence"
_PARTIAL_SYNTHESIS_TEXT = "This partial answer includes only the opening analysis. " * 4


@dataclass(frozen=True)
class SynthesisCall:
    """Record one provider request, including its legacy output allowance."""

    stage: str
    prompt: str
    system: str
    allowance: int


class PipelineModels(ResearchModels):
    """Record real research requests and inject failures at the model boundary."""

    def __init__(self) -> None:
        super().__init__()
        self.batches: list[list[str]] = []
        self.query_batches: list[list[str]] = []
        self.fact_calls: list[tuple[str, str, int]] = []
        self.synthesis_calls: list[SynthesisCall] = []
        self.structured_calls = 0
        self.refuse: str | None = None
        self.failure_finish_reason: str | None = None
        self.synthesis_replies: dict[str, LLMResponse] = {}
        self.refuse_clustering = False
        self.sibling_started = asyncio.Event()
        self.sibling_cancelled = False
        self.map_failed = False
        self.reduce_failed = False

    def is_configured(self) -> bool:
        """Advertise a configured language model to research preflight."""
        return True

    def list_providers(self) -> list[str]:
        """Advertise the embedding model used by the search index."""
        return [self.name]

    async def embed_query(self, queries: list[str]) -> list[list[float]]:
        """Look up only initial search hits, not expansion queries."""
        self.query_batches.append(list(queries))
        if queries == [_RESEARCH_QUERY]:
            return [[1.0, 0.0, 0.0]]
        return await super().embed_query(queries)

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Reject optional code or a requested failure of existing embeddings."""
        self.batches.append(list(texts))
        if self.refuse_clustering or any(_IMPORT_TEXT in text for text in texts):
            raise RuntimeError("file embeddings unavailable")
        return await super().embed_batch(texts)

    async def complete_structured(
        self, *, prompt: str, json_schema: dict, **kwargs: Any
    ) -> dict:
        """Count exploration calls alongside unstructured model requests."""
        self.structured_calls += 1
        return await super().complete_structured(
            prompt=prompt, json_schema=json_schema, **kwargs
        )

    async def complete(self, prompt: str, **kwargs: Any) -> LLMResponse:
        """Return stable facts and synthesis replies with injectable failures."""
        system = kwargs["system"]
        allowance = kwargs["max_completion_tokens"]
        if "Extract atomic facts from this source material:" in prompt:
            self.fact_calls.append((prompt, system, allowance))
            source = prompt.split("### ", 1)[1].splitlines()[0]
            return LLMResponse(
                json.dumps(
                    [
                        {
                            "statement": f"Preserves implementation of {source}",
                            "source": source,
                            "location": "lines 1-1",
                            "confidence": "definite",
                        }
                    ]
                ),
                30,
                "test",
            )

        if "Analyze the following sources" in prompt:
            stage = "map"
        elif "You have been provided with analyses" in prompt:
            stage = "reduce"
        else:
            stage = "single"
        self.synthesis_calls.append(SynthesisCall(stage, prompt, system, allowance))
        if await self._should_fail_synthesis(stage, prompt):
            if self.failure_finish_reason is None:
                raise RuntimeError("synthesis refused")
            return LLMResponse(
                _PARTIAL_SYNTHESIS_TEXT, 30, "test", self.failure_finish_reason
            )
        if stage in self.synthesis_replies:
            return self.synthesis_replies[stage]
        return LLMResponse(self._synthesis_text(stage, prompt), 30, "test")

    def _synthesis_text(self, stage: str, prompt: str) -> str:
        """Return the baseline text used to compare synthesis attempts."""
        if stage == "map":
            return "The loop uses `$items[1]` and `$items[2]`."
        return "The implementation is described in the sources. " * 4

    async def _should_fail_synthesis(self, stage: str, prompt: str) -> bool:
        """Trigger a selected failure while holding a sibling open for map cleanup."""
        if self.refuse == "cancel":
            raise asyncio.CancelledError
        if self.refuse == "all" or (self.refuse == "single" and _IMPORT_TEXT in prompt):
            return True
        if self.refuse == "reduce" and stage == "reduce" and not self.reduce_failed:
            self.reduce_failed = True
            return True
        if self.refuse != "map" or stage != "map":
            return False
        if _IMPORT_TEXT in prompt:
            await self.sibling_started.wait()
            self.map_failed = True
            return True
        if self.map_failed:
            return False
        self.sibling_started.set()
        try:
            return await asyncio.Future[bool]()
        except asyncio.CancelledError:
            self.sibling_cancelled = True
            raise


class FullyEmbeddedPipelineModels(PipelineModels):
    """Allow the gap check to count embeddings."""

    output_dims = 3


_BRACKETED_CODE = """In prose: $items[1], $items[2][1], $items [2][1], $items[010].
Inline: `$items[1]`, `$items[2][1]`, `$items [2][1]`, `$items[010]`.

```php
$items[1];
$items[2][1];
$items [2][1];
$items[010];
```

A claim with unsorted references [11][2][1]."""


def _reference_rows(rows: list[str]) -> dict[str, int]:
    """Read file-to-number pairs, including paths that contain brackets."""
    references = {}
    for row in rows:
        number, path = row.removeprefix("[").split("] ", 1)
        references[path] = int(number)
    return references


def _prompt_references(prompt: str) -> dict[str, int]:
    """Read only the source rows, stopping before any ordering guidance."""
    table = prompt.split("Use these reference numbers for citations:\n\n", 1)[1]
    return _reference_rows(table.split("\n\n", 1)[0].splitlines())


class CitingPipelineModels(PipelineModels):
    """Cite the exact numbers supplied to the model and echo map summaries."""

    def _synthesis_text(self, stage: str, prompt: str) -> str:
        """Expose both model output and cluster text to end-to-end checks."""
        if stage == "reduce":
            _, summaries = prompt.split("\n\n" + "=" * 80 + "\n\n", 1)
            return summaries.split("\n\nProvide a complete, integrated analysis", 1)[0]

        claims = [
            f"Implementation in {path} [{number}]."
            for path, number in _prompt_references(prompt).items()
        ]
        return "\n".join([*claims, "", _BRACKETED_CODE])


def _seed_pipeline(
    index: ObservedIndex,
    models: PipelineModels,
    sizes: list[int],
    *,
    changed: bool = False,
    first_path: str = "Z.php",
) -> None:
    """Provide only today's files as semantic hits, with controlled cluster sizes."""
    embeddings = []
    for i, size in enumerate(sizes):
        path = first_path if i == 0 else f"ZZ{i}.php"
        code = f"<?php use Lib\\Task; class Today{i} {{}}"
        hit = _seed(index, path, code, constant=f"TODAY_{i}")
        models.token_sizes[code] = size
        models.token_sizes[f"# Lines 1-1\n{code}"] = size
        embeddings.append(
            {
                "chunk_id": hit["id"],
                "provider": models.name,
                "model": models.model,
                "dims": 3,
                "embedding": [1.0, i / 10, 0.0],
            }
        )
        if changed and i == 0:
            _write(index, path, code + " // edited")
    index.insert_embeddings_batch(embeddings)


def _add_pipeline_import(
    index: ObservedIndex, models: PipelineModels, *, embedded: bool = False
) -> None:
    """Add indexed evidence whose rendered size exceeds its stored text estimate."""
    hit = _seed(index, "A.php", _IMPORT_CODE, constant="OPTIONAL_CONSTANT")
    if embedded:
        # Opposite to the query, so the file is still found only as an import.
        index.insert_embeddings_batch(
            [
                {
                    "chunk_id": hit["id"],
                    "provider": models.name,
                    "model": models.model,
                    "dims": 3,
                    "embedding": [-1.0, 0.0, 0.0],
                }
            ]
        )
    models.token_sizes[f"# Lines 1-1\n{_IMPORT_CODE}"] = 8_000


async def _code_research(
    provider: Any,
    models: Any,
    *,
    algorithm: Literal["v2", "v3"] = "v2",
    import_limit: int = 10,
) -> dict:
    """Invoke the real MCP entry through its factory, strategy and synthesis."""
    config = Config(
        target_dir=provider.get_base_directory(),
        skip_layers={"env", "global", "local_config", "config_file", "cli"},
        research=ResearchConfig(
            algorithm=algorithm,
            query_expansion_enabled=False,
            depth_exploration_enabled=True,
            import_resolution_enabled=True,
            import_resolution_max_files=import_limit,
            window_expansion_enabled=False,
        ),
    )
    return await deep_research_impl(
        _services(provider, models), models, models, _RESEARCH_QUERY, config=config
    )


class GapPipelineModels(PipelineModels):
    """Keep the initial and gap searches on opposite sides of the test index."""

    async def embed_query(self, queries: list[str]) -> list[list[float]]:
        """Give the gap query its own semantic neighborhood."""
        if queries == [_GAP_QUERY]:
            self.query_batches.append(list(queries))
            return [[-1.0, 0.0, 0.0]]
        return await super().embed_query(queries)

    async def rerank(
        self, query: str, documents: list[str], top_k: int | None = None
    ) -> list[RerankResult]:
        """Rank the gap above its control, with room for a normal import at the cut."""
        return [
            RerankResult(i, 0.7 if "class Gap" in document else 0.1)
            for i, document in enumerate(documents)
        ][:top_k]


def _seed_split_pipeline(
    index: ObservedIndex, models: GapPipelineModels, main_code: str, gap_code: str
) -> None:
    """Index disjoint search hits so an import of the gap source is first seen late."""
    main = _seed(index, "Main.php", main_code)
    gap = _seed(index, "Gap.php", gap_code)
    decoy = _seed(index, "Decoy.php", "<?php class Decoy {}")
    index.insert_embeddings_batch(
        [
            {
                "chunk_id": chunk["id"],
                "provider": models.name,
                "model": models.model,
                "dims": 3,
                "embedding": vector,
            }
            for chunk, vector in [
                (main, [1.0, 0.0, 0.0]),
                (gap, [-1.0, 0.0, 0.0]),
                (decoy, [-0.8, 0.6, 0.0]),
            ]
        ]
    )
    models.with_gap = True


async def test_code_research_shares_new_import_limit_between_depth_and_gap(index):
    models = GapPipelineModels()
    _composer(index)
    _seed_split_pipeline(
        index, models, "<?php use Lib\\First;", "<?php use Psr\\{Second};\nclass Gap {}"
    )
    _seed(index, "First.php", "<?php namespace Lib; class First {}")
    _seed(index, "psr/Second.php", "<?php namespace Psr; class Second {}")

    answer = await _code_research(index, models, import_limit=1)

    (call,) = models.synthesis_calls
    sections = _source_sections(call.prompt)
    assert "### First.php\n" in sections
    assert "### psr/Second.php\n" not in sections
    assert set(_prompt_references(call.prompt)) == {"Main.php", "Gap.php", "First.php"}
    assert set(answer["metadata"]["sources"]["files"]) == {
        "Main.php",
        "Gap.php",
        "First.php",
    }
    _assert_one_candidate_query(index, "first")


async def test_code_research_appends_gap_only_today_import_after_the_cut(index):
    models = GapPipelineModels()
    _seed_split_pipeline(
        index,
        models,
        "<?php require './Today.php';",
        "<?php require './Extra.php';\nclass Gap {}",
    )
    _seed(index, "Today.php", "<?php class Today {}")
    _seed(index, "Extra.php", "<?php class Extra {}")

    answer = await _code_research(index, models, import_limit=1)

    (call,) = models.synthesis_calls
    sections = _source_sections(call.prompt)
    assert sections.index("### Today.php\n") < sections.index("### Extra.php\n")
    references = _prompt_references(call.prompt)
    assert set(references) == {"Main.php", "Gap.php", "Today.php", "Extra.php"}
    assert references["Extra.php"] == 4
    assert set(answer["metadata"]["sources"]["files"]) == set(references)


_CITATION_ORDER = (
    "When several citations follow each other, write them in ascending order, "
    "for example {example}. Never reorder or change numbers inside code."
)


def _without_import_section(prompt: str) -> str:
    """Remove only the appended file's source section."""
    prefix, added = prompt.split("\n\n### A.php\n", 1)
    border = "=" * 80 + "\n"
    opening, _, suffix = added.split(border, 2)
    assert opening == ""
    return prefix + "\n" + suffix


def _without_import_reference(
    prompt: str, reference: int, example_after: str, example_before: str = ""
) -> str:
    """Undo exactly the added table row and its expected ordering sentence."""
    order_after = _CITATION_ORDER.format(example=example_after)
    added = f"\n[{reference}] A.php\n\n{order_after}\n\n"
    assert prompt.count(added) == 1
    baseline = "\n\n"
    if example_before:
        baseline += f"{_CITATION_ORDER.format(example=example_before)}\n\n"
    return prompt.replace(added, baseline, 1)


@pytest.mark.parametrize("cluster_sizes", [[20_000], [20_000, 49_000, 49_000]])
async def test_code_research_adds_only_synthesis_evidence(index, cluster_sizes):
    baseline_models = PipelineModels()
    _seed_pipeline(index, baseline_models, cluster_sizes)
    baseline = await _code_research(index, baseline_models)
    models = PipelineModels()
    models.token_sizes.update(baseline_models.token_sizes)
    _add_pipeline_import(index, models)

    answer = await _code_research(index, models)

    assert models.batches == baseline_models.batches
    assert models.query_batches == baseline_models.query_batches
    assert models.fact_calls == baseline_models.fact_calls
    assert len(models.fact_calls) == len(cluster_sizes)
    assert models.structured_calls == baseline_models.structured_calls
    assert len(models.synthesis_calls) == len(baseline_models.synthesis_calls)
    assert len(models.synthesis_calls) == (1 if len(cluster_sizes) == 1 else 4)
    reference = len(cluster_sizes) + 1
    updated_calls = 0
    for before, after in zip(baseline_models.synthesis_calls, models.synthesis_calls):
        assert (after.stage, after.allowance) == (before.stage, before.allowance)
        expected_system = before.system
        if after.stage == "map" and _IMPORT_TEXT in after.prompt:
            example = '     * "Result dataclass [{}] stores similarity scores"'
            assert example.format(1) in expected_system
            expected_system = expected_system.replace(
                example.format(1), example.format(reference), 1
            )
        assert after.system == expected_system
        assert "OPTIONAL_CONSTANT" not in after.prompt
        assert "TODAY_0" in after.prompt
        assert "## Verified Facts" in after.prompt
        if _IMPORT_TEXT in after.prompt:
            without_import = _without_import_section(after.prompt)
            assert (
                _without_import_reference(without_import, reference, f"[1][{reference}]")
                == before.prompt
            )
            assert f"[1] Z.php\n[{reference}] A.php" in after.prompt
            assert "Preserves implementation of Z.php" in after.prompt
            updated_calls += 1
        elif after.stage == "reduce":
            assert f"[{reference}] A.php\n\n" in after.prompt
            assert "**Files**: Z.php, A.php" in after.prompt
            loop = "The loop uses `$items[1]` and `$items[2]`."
            assert f"**Files**: Z.php\n\n{loop}" in before.prompt
            assert f"**Files**: Z.php, A.php\n\n{loop}" in after.prompt
            assert (
                _without_import_reference(
                    after.prompt, reference, "[1][3][4]", "[1][2][3]"
                ).replace("**Files**: Z.php, A.php", "**Files**: Z.php", 1)
                == before.prompt
            )
        else:
            assert after.prompt == before.prompt
    assert updated_calls == 1
    assert f"[{reference}] A.php" in answer["answer"]
    assert answer["metadata"].pop("sources")["files"] == [
        "A.php",
        *baseline["metadata"].pop("sources")["files"],
    ]
    assert answer["metadata"] == baseline["metadata"]


@pytest.mark.parametrize(
    "cluster_sizes", [[20_000], [20_000, 49_000, 49_000]], ids=["single", "map-reduce"]
)
async def test_code_research_preserves_cited_sources_and_code(index, cluster_sizes):
    models = CitingPipelineModels()
    bracketed_path = "Example [2][1].php"
    _seed_pipeline(index, models, cluster_sizes, first_path=bracketed_path)
    _add_pipeline_import(index, models)
    expected_refs = {bracketed_path: 1, "A.php": 2}
    if len(cluster_sizes) > 1:
        expected_refs = {bracketed_path: 1, "ZZ1.php": 2, "ZZ2.php": 3, "A.php": 4}

    result = await _code_research(index, models)

    body, footer = result["answer"].split("\n\n---\n\n## Sources\n\n", 1)
    footer_refs = _reference_rows(
        [
            line.split(" ", 1)[1].split(" (", 1)[0]
            for line in footer.splitlines()
            if line.startswith(("├── [", "└── ["))
        ]
    )
    assert footer_refs == expected_refs
    assert sorted(footer_refs) == result["metadata"]["sources"]["files"]
    assert sorted(
        line for line in body.splitlines() if line.startswith("Implementation in ")
    ) == sorted(f"Implementation in {path} [{num}]." for path, num in footer_refs.items())
    assert body.count(_BRACKETED_CODE) == len(cluster_sizes)
    calls = models.synthesis_calls
    if len(cluster_sizes) == 1:
        assert [call.stage for call in calls] == ["single"]
        assert _prompt_references(calls[0].prompt) == footer_refs
    else:
        assert [call.stage for call in calls] == ["map", "map", "map", "reduce"]
        tables = [_prompt_references(call.prompt) for call in calls[:-1]]
        assert {frozenset(table.items()) for table in tables} == {
            frozenset({bracketed_path: 1, "A.php": 4}.items()),
            frozenset({"ZZ1.php": 2}.items()),
            frozenset({"ZZ2.php": 3}.items()),
        }
        assert _prompt_references(calls[-1].prompt) == footer_refs


async def test_code_research_still_raises_for_existing_embedding_failure(index):
    baseline = PipelineModels()
    baseline.refuse_clustering = True
    _seed_pipeline(index, baseline, [2_000, 2_000])
    models = PipelineModels()
    models.refuse_clustering = True
    models.token_sizes.update(baseline.token_sizes)

    with pytest.raises(RuntimeError, match="file embeddings unavailable"):
        await _code_research(index, baseline)
    _add_pipeline_import(index, models)
    with pytest.raises(RuntimeError, match="file embeddings unavailable"):
        await _code_research(index, models)

    assert models.batches == baseline.batches
    assert not models.synthesis_calls and not baseline.synthesis_calls


@pytest.mark.parametrize("changed", [False, True], ids=["fresh", "changed"])
async def test_full_groups_leave_no_import_in_the_answer(index, changed):
    baseline_models = PipelineModels()
    _seed_pipeline(index, baseline_models, [50_000] * 10)
    baseline = await _code_research(index, baseline_models)
    models = PipelineModels()
    models.token_sizes.update(baseline_models.token_sizes)
    _add_pipeline_import(index, models)
    models.token_sizes[f"# Lines 1-1\n{_IMPORT_CODE}"] = 50_000
    if changed:
        _write(index, "A.php", _IMPORT_CODE + " // edited")

    answer = await _code_research(index, models)

    assert answer == baseline
    assert models.synthesis_calls == baseline_models.synthesis_calls
    assert [call.stage for call in models.synthesis_calls] == ["map"] * 10 + ["reduce"]
    assert "A.php" not in answer["answer"]
    assert "warnings" not in answer["metadata"]


@pytest.mark.parametrize(
    ("code", "last_line"),
    [
        pytest.param(
            f"<?php /*\n{'p' * 8_500}\n{'q' * 8_500}\n"
            "*/ namespace Lib; class Task {}",
            3,
            id="long-prefix",
        ),
        pytest.param(
            f"<?php namespace Lib; class Task {{ const VALUE = '{'x' * 17_000}'; }}",
            1,
            id="long-class-line",
        ),
    ],
)
async def test_diff_read_omits_import_with_a_shortened_chunk(index, code, last_line):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    _seed_pipeline(index, models, [1_000])
    baseline = await _code_research(provider, models)
    hit = _seed(index, "A.php", code)
    excerpts = await FileReader(_services(provider, models)).read_files_with_budget(
        [hit], models
    )

    answer = await _code_research(provider, models)

    assert isinstance(excerpts["A.php"], BudgetedSourceExcerpt)
    assert excerpts["A.php"].line_spans == {None: [(1, last_line)]}
    assert excerpts["A.php"] == code[:16_000]
    assert answer == baseline
    assert models.synthesis_calls[0] == models.synthesis_calls[1]
    assert answer["metadata"]["sources"]["files"] == ["Z.php"]


async def test_diff_read_accepts_an_unchanged_crlf_import(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    _seed_pipeline(index, models, [1_000])
    code = "<?php\r\nnamespace Lib;\r\nclass Task {\r\n    const VALUE = 7;\r\n}\r\n"
    await _index_php(index, _write(index, "A.php", code))

    answer = await _code_research(provider, models, algorithm="v3")

    assert answer["metadata"]["sources"]["files"] == ["A.php", "Z.php"]
    assert "[2] A.php" in answer["answer"]
    (call,) = models.synthesis_calls
    assert code.replace("\r\n", "\n") in call.prompt
    assert "warnings" not in answer["metadata"]


async def _index_diff_research_entry(
    index: ObservedIndex, models: PipelineModels, use: str
) -> None:
    """Index an entry point and expose only its class to semantic search."""
    code = f"<?php\n{use}\nclass Entry {{}}\n"
    await _index_php(index, _write(index, "Z.php", code))
    (entry,) = [
        chunk
        for chunk in _fetch_import_chunks("Z.php", index, 0.3)
        if chunk["chunk_type"] == "class"
    ]
    index.insert_embeddings_batch(
        [
            {
                "chunk_id": entry["id"],
                "provider": models.name,
                "model": models.model,
                "dims": 3,
                "embedding": [1.0, 0.0, 0.0],
            }
        ]
    )


def _shifted_declaration(padding: int) -> str:
    """Place the declaration near the character cap without moving its decoy."""
    methods = []
    for i in range(70):
        extra = "x" * padding if i == 20 else ""
        methods.append(
            f"    public function m{i}(int $a): int {{ "
            f"return compute($a, 'text number {i}{extra}', {i}) + {i}; }}\n"
        )
    return (
        "<?php\n$text = 'class Task {}';\n"
        + "\n" * 11_500
        + f"class Big {{\n{''.join(methods)}}}\nclass Task {{}}\n"
    )


@pytest.mark.parametrize(
    ("padding", "tail", "accepted"),
    [
        pytest.param(59, "", False, id="before-declaration"),
        pytest.param(55, "class Ta", False, id="inside-declaration"),
        pytest.param(52, "class Task {}\n", True, id="after-declaration"),
    ],
)
async def test_diff_read_requires_the_real_declaration_line(
    index, padding, tail, accepted
):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    code = _shifted_declaration(padding)
    await _index_php(index, _write(index, "A.php", code))
    await _index_diff_research_entry(index, models, "use Task;")
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(chunks, models))["A.php"]
    assert len(excerpt) == 16_000
    assert "$text = 'class Task {}';" in excerpt
    assert excerpt.endswith(f"69', 69) + 69; }}\n}}\n{tail}")
    assert ("\nclass Task {}\n" in excerpt) is accepted

    answer = await _code_research(provider, models)

    (call,) = models.synthesis_calls
    assert ("### A.php\n" in _source_sections(call.prompt)) is accepted
    assert answer["metadata"]["sources"]["files"] == (
        ["A.php", "Z.php"] if accepted else ["Z.php"]
    )


_SQL_WITH_DOUBLE_QUOTES = (
    r'return "SELECT id, email, created_at FROM users WHERE name = \"x\" '
    'AND state = 1 ORDER BY created_at";'
)
_SQL_WITH_SINGLE_QUOTES = (
    r"return 'SELECT id, email, created_at FROM users WHERE name = \'x\' "
    "AND state = 1 ORDER BY created_at';"
)


def _sql_class(statement: str) -> str:
    """Put an escaped query in a method so the parser indexes embedded evidence."""
    return (
        "<?php\nnamespace Lib;\nclass Task {\n    public function q() {\n"
        f"        {statement}\n    }}\n}}\n"
    )


@pytest.mark.parametrize(
    "statement",
    [_SQL_WITH_DOUBLE_QUOTES, _SQL_WITH_SINGLE_QUOTES],
    ids=["double", "single"],
)
async def test_diff_read_lists_whole_import_with_normalized_sql(index, statement):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    code = _sql_class(statement)
    await _index_php(index, _write(index, "A.php", code))
    await _index_diff_research_entry(index, models, r"use Lib\Task;")
    (sql,) = [
        chunk
        for chunk in _fetch_import_chunks("A.php", index, 0.3)
        if chunk["symbol"] == "embedded_sql_line_5"
    ]
    assert sql["content"] not in code

    answer = await _code_research(provider, models)

    (call,) = models.synthesis_calls
    assert code.rstrip() in _source_sections(call.prompt)
    assert answer["metadata"]["sources"]["files"] == ["A.php", "Z.php"]


@pytest.mark.parametrize(
    "cut_sql", [False, True], ids=["whole-sql-line", "cut-sql-line"]
)
async def test_diff_read_requires_normalized_sql_lines_in_a_cut_file(index, cut_sql):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    code = _sql_class(_SQL_WITH_DOUBLE_QUOTES) + " " * 17_000
    await _index_php(index, _write(index, "A.php", code))
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    (sql,) = [chunk for chunk in chunks if chunk["symbol"] == "embedded_sql_line_5"]
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(chunks, models))["A.php"]
    assert isinstance(excerpt, BudgetedSourceExcerpt)
    assert excerpt.line_spans is not None
    assert _SQL_WITH_DOUBLE_QUOTES in excerpt and sql["content"] not in excerpt
    if cut_sql:
        cut = excerpt.index("ORDER BY", excerpt.index(_SQL_WITH_DOUBLE_QUOTES))
        provider.transient_source_budget_bytes = cut * 4
        shortened = (await reader.read_files_with_budget(chunks, models))["A.php"]
        assert shortened == excerpt[:cut]
        assert _SQL_WITH_DOUBLE_QUOTES not in shortened

    evidence = await read_import_evidence([], {}, chunks, reader, models)

    if cut_sql:
        assert evidence is None
    else:
        assert evidence is not None
        assert evidence.contents == {"A.php": excerpt}


@pytest.mark.parametrize(
    ("suffix", "accepted"),
    [
        pytest.param("{}" + " " * 17_000, True, id="only-trailing-spaces-cut"),
        pytest.param(
            "{ const VALUE = '" + "x" * 17_000 + "end'; }",
            False,
            id="class-body-cut",
        ),
    ],
)
async def test_diff_read_distinguishes_complete_code_on_a_cut_single_line(
    index, suffix, accepted
):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    code = f"<?php class Task {suffix}"
    await _index_php(index, _write(index, "A.php", code))
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    assert chunks
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(chunks, models))["A.php"]
    assert excerpt == code[:16_000]

    evidence = await read_import_evidence([], {}, chunks, reader, models)

    assert (evidence is not None) is accepted


async def test_diff_read_accepts_normalized_sql_at_a_cut_before_the_newline(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    line = f"<?php class Task {{ function q() {{ {_SQL_WITH_DOUBLE_QUOTES} }} }}"
    code = line + "\n" + " " * 17_000
    await _index_php(index, _write(index, "A.php", code))
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    (sql,) = [chunk for chunk in chunks if chunk["symbol"] == "embedded_sql_line_1"]
    assert sql["content"] not in line
    provider.transient_source_budget_bytes = len(line) * 4
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(chunks, models))["A.php"]
    assert excerpt == line

    evidence = await read_import_evidence([], {}, chunks, reader, models)

    assert evidence is not None
    assert evidence.contents == {"A.php": line}


async def test_diff_read_accepts_an_indexed_chunk_ending_on_a_blank_line(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    prefix = "$load = function () {\n    prepare();\n"
    code = f"<?php\n{prefix}\n    class Task {{}}\n}};\n" + " " * 17_000
    await _index_php(index, _write(index, "A.php", code))
    (block,) = [
        chunk
        for chunk in _fetch_import_chunks("A.php", index, 0.3)
        if chunk["chunk_type"] == "block" and "prepare();" in chunk["code"]
    ]
    assert block["end_line"] == 4
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget([block], models))["A.php"]
    assert excerpt == prefix

    evidence = await read_import_evidence([], {}, [block], reader, models)

    assert evidence is not None
    assert evidence.contents == {"A.php": prefix}


async def _read_diff_import_candidate(
    index: ObservedIndex, provider: _DiffResearchProvider, models: PipelineModels
) -> BudgetedSourceExcerpt:
    """Read the candidate before import verification decides whether to place it."""
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(chunks, models))["A.php"]
    assert isinstance(excerpt, BudgetedSourceExcerpt)
    return excerpt


@pytest.mark.parametrize(
    ("damage", "cut"),
    [
        pytest.param("offset", True, id="old-offset-cut"),
        pytest.param("latin1", False, id="latin1-whole"),
        pytest.param("latin1", True, id="latin1-cut"),
        pytest.param("revision", False, id="wrong-revision-whole"),
        pytest.param("revision", True, id="wrong-revision-cut"),
    ],
)
async def test_diff_read_rejects_unmatched_php_chunk_text(index, damage, cut):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    padding = " " * 17_000 if cut else ""
    target = index.get_base_directory() / "A.php"
    if damage == "offset":
        declaration = "class Task {}"
        target.write_bytes(("\n" * 20 + f"<?php\n{declaration}\n" + padding).encode())
        await _index_php(index, target)
        index.execute_query(
            "UPDATE chunks SET start_line = start_line - 20, end_line = end_line - 20"
        )
    elif damage == "latin1":
        declaration = "class Task { const LABEL = 'café'; }"
        target.write_bytes(f"<?php\n{declaration}\n{padding}".encode("latin-1"))
        await _index_php(index, target)
    else:
        declaration = "class Task { const VALUE = 2; }"
        target.write_bytes(f"<?php\n{declaration}\n{padding}".encode())
        await _index_php(index, target)
        current_code = f"<?php\nclass Task {{ const VALUE = 1; }}\n{padding}"
        target.write_bytes(current_code.encode())
        index.execute_query(
            "UPDATE files SET content_hash = ? WHERE path = ?",
            [xxhash.xxh3_64(target.read_bytes()).hexdigest(), "A.php"],
        )
    (stored,) = _class_chunks(index, "A.php")
    assert declaration in stored["code"]
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert (excerpt.line_spans is not None) is cut
    assert declaration not in excerpt
    if damage == "offset":
        assert not excerpt.strip()
    elif damage == "latin1":
        assert "LABEL = 'caf';" in excerpt
    else:
        assert "VALUE = 1" in excerpt
    await _index_diff_research_entry(index, models, "use Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["Z.php"]


@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut"])
async def test_diff_read_rejects_an_embedded_sql_row_with_a_different_query(index, cut):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    padding = " " * 17_000 if cut else ""
    code = _sql_class(_SQL_WITH_DOUBLE_QUOTES) + padding
    await _index_php(index, _write(index, "A.php", code))
    (sql,) = [
        chunk
        for chunk in _fetch_import_chunks("A.php", index, 0.3)
        if chunk["chunk_type"] == ChunkType.EMBEDDED_SQL.value
    ]
    assert "state = 1" in sql["code"]
    assert sql["code"] not in code
    index.execute_query(
        "UPDATE chunks SET code = ? WHERE id = ?",
        [sql["code"].replace("state = 1", "state = 2"), sql["id"]],
    )
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert (excerpt.line_spans is not None) is cut
    assert _SQL_WITH_DOUBLE_QUOTES in excerpt
    await _index_diff_research_entry(index, models, r"use Lib\Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["Z.php"]


@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut"])
async def test_diff_read_does_not_unescape_a_class_chunk(index, cut):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    declaration = r"class Task { const LABEL = 'first\nsecond'; }"
    padding = " " * 17_000 if cut else ""
    code = f"<?php\n{declaration}\n{padding}"
    await _index_php(index, _write(index, "A.php", code))
    (stored,) = _class_chunks(index, "A.php")
    assert declaration in stored["code"]
    rewritten = stored["code"].replace(r"\n", "\n")
    index.execute_query(
        "UPDATE chunks SET code = ? WHERE chunk_type = 'class'", [rewritten]
    )
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert (excerpt.line_spans is not None) is cut
    assert declaration in excerpt
    assert rewritten not in excerpt
    await _index_diff_research_entry(index, models, "use Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["Z.php"]


@pytest.mark.parametrize("cut", [False, True], ids=["whole", "cut"])
async def test_diff_read_accepts_split_chunk_text_below_its_reported_line(index, cut):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    statements = "".join(f"echo '{letter * 170}';\n" for letter in "abcdefgh")
    padding = " " * 17_000 if cut else ""
    code = f"<?php\nif (true) {{\nclass Task {{}}\n\n{statements}}}\n{padding}"
    await _index_php(index, _write(index, "A.php", code))
    (first_part,) = [
        chunk
        for chunk in _fetch_import_chunks("A.php", index, 0.3)
        if chunk["symbol"] == "statement_line_2_part1"
    ]
    start, end = first_part["start_line"], first_part["end_line"]
    own_lines = "\n".join(code.split("\n")[start - 1 : end])
    assert first_part["content"] not in own_lines
    assert first_part["content"] in code
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert (excerpt.line_spans is not None) is cut
    await _index_diff_research_entry(index, models, "use Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["A.php", "Z.php"]


async def test_diff_read_does_not_match_an_earlier_decoy_for_a_shifted_row(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    decoy = "$text = 'class Task {}';"
    code = f"<?php\n{decoy}\n" + "\n" * 20 + "class Task {}\n" + " " * 17_000
    await _index_php(index, _write(index, "A.php", code))
    index.execute_query(
        "UPDATE chunks SET start_line = 10, end_line = 10 WHERE chunk_type = 'class'"
    )
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert excerpt.line_spans is not None
    assert decoy in excerpt
    assert excerpt.count("class Task {}") == 1
    await _index_diff_research_entry(index, models, "use Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["Z.php"]


async def test_diff_read_accepts_complete_escaped_sql_on_a_cut_line(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    line = f"<?php class Task {{ function q() {{ {_SQL_WITH_DOUBLE_QUOTES} }} }}"
    code = line + " " * 17_000
    await _index_php(index, _write(index, "A.php", code))
    excerpt = await _read_diff_import_candidate(index, provider, models)
    assert excerpt == code[:16_000]
    assert excerpt.line_spans is not None
    assert _SQL_WITH_DOUBLE_QUOTES in excerpt
    await _index_diff_research_entry(index, models, "use Task;")

    answer = await _code_research(provider, models)

    assert answer["metadata"]["sources"]["files"] == ["A.php", "Z.php"]


async def test_diff_read_cannot_continue_below_a_cut_line_read_out_of_order(index):
    models = PipelineModels()
    provider = _DiffResearchProvider(index)
    declaration = "class Task {}"
    next_line = "$next = 1;"
    prefix = f"<?php\n{declaration}"
    code = f"{prefix}{' ' * 100}\n{next_line}\n"
    await _index_php(index, _write(index, "A.php", code))
    index.execute_query(
        "UPDATE chunks SET code = ? WHERE chunk_type = 'class'",
        [f"{declaration}\n{next_line}"],
    )
    chunks = _fetch_import_chunks("A.php", index, 0.3)
    (task,) = [row for row in chunks if row["chunk_type"] == ChunkType.CLASS.value]
    (block,) = [row for row in chunks if row["code"] == next_line]
    assert task["start_line"] == task["end_line"] == 2
    assert block["start_line"] == block["end_line"] == 3
    pending = [block, task]
    expected_excerpt = f"{next_line}{EXCERPT_SEPARATOR}{prefix}"
    provider.transient_source_budget_bytes = len(expected_excerpt) * 4
    reader = FileReader(_services(provider, models))
    excerpt = (await reader.read_files_with_budget(pending, models))["A.php"]
    assert excerpt == expected_excerpt

    evidence = await read_import_evidence([], {}, pending, reader, models)

    assert evidence is None


@pytest.mark.parametrize(
    ("stage", "finish_reason"),
    [
        pytest.param("single", None, id="single-exception"),
        pytest.param("map", None, id="map-exception"),
        pytest.param("reduce", None, id="reduce-exception"),
        pytest.param("single", "length", id="single-length"),
        pytest.param("map", "length", id="map-length"),
        pytest.param("reduce", "length", id="reduce-length"),
        pytest.param("single", "max_tokens", id="single-max_tokens"),
        pytest.param(
            "single", "model_context_window_exceeded", id="single-context-window"
        ),
    ],
)
async def test_failed_synthesis_retries_the_entire_original_attempt(
    index, stage, finish_reason
):
    baseline_models = PipelineModels()
    sizes = [20_000] if stage == "single" else [36_000] * 3
    _seed_pipeline(index, baseline_models, sizes, changed=True)
    baseline = await _code_research(index, baseline_models)
    models = PipelineModels()
    models.token_sizes.update(baseline_models.token_sizes)
    _add_pipeline_import(index, models)
    models.refuse = stage
    models.failure_finish_reason = finish_reason
    messages = io.StringIO()
    sink = logger.add(messages, level="WARNING")
    try:
        answer = await asyncio.wait_for(_code_research(index, models), timeout=30)
    finally:
        logger.remove(sink)

    assert answer == baseline
    assert "Files changed since indexing: `Z.php`." in answer["answer"]
    assert models.batches == baseline_models.batches
    assert models.fact_calls == baseline_models.fact_calls
    assert models.structured_calls == baseline_models.structured_calls
    retry_calls = len(baseline_models.synthesis_calls)
    assert models.synthesis_calls[-retry_calls:] == baseline_models.synthesis_calls
    first_attempt = models.synthesis_calls[:-retry_calls]
    assert any(_IMPORT_TEXT in call.prompt for call in first_attempt)
    assert [call.stage for call in first_attempt] == {
        "single": ["single"],
        "map": ["map", "map"],
        "reduce": ["map", "map", "map", "reduce"],
    }[stage]
    if stage == "map":
        assert models.sibling_cancelled
    assert messages.getvalue().count("retrying without them") == 1
    assert _IMPORT_TEXT not in messages.getvalue()
    assert not any(
        task.get_name().startswith("synthesis-map-") for task in asyncio.all_tasks()
    )


@pytest.mark.parametrize("stage", ["single", "map", "reduce"])
async def test_synthesis_without_extra_imports_returns_cutoff_reply(index, stage):
    models = CitingPipelineModels()
    sizes = [20_000] if stage == "single" else [36_000] * 3
    _seed_pipeline(index, models, sizes)
    models.synthesis_replies[stage] = LLMResponse(
        _PARTIAL_SYNTHESIS_TEXT, 30, "test", "length"
    )

    result = await _code_research(index, models)

    assert _PARTIAL_SYNTHESIS_TEXT.strip() in result["answer"]
    assert [call.stage for call in models.synthesis_calls] == (
        ["single"] if stage == "single" else ["map", "map", "map", "reduce"]
    )
    assert result["metadata"]["sources"]["files"] == (
        ["Z.php"] if stage == "single" else ["Z.php", "ZZ1.php", "ZZ2.php"]
    )


async def test_second_synthesis_attempt_returns_cutoff_reply(index):
    models = FullyEmbeddedPipelineModels()
    _seed_pipeline(index, models, [20_000])
    _add_pipeline_import(index, models, embedded=True)
    models.refuse = "single"
    models.failure_finish_reason = "length"
    retry_text = "The original files support this still incomplete analysis. " * 4
    models.synthesis_replies["single"] = LLMResponse(retry_text, 30, "test", "length")

    result = await _code_research(index, models)

    first, second = models.synthesis_calls
    assert _IMPORT_TEXT in first.prompt
    assert _IMPORT_TEXT not in second.prompt
    assert result["answer"].startswith(retry_text.strip())
    assert result["metadata"]["sources"]["files"] == ["Z.php"]


@pytest.mark.parametrize("finish_reason", [None, "end_turn"], ids=["missing", "unknown"])
async def test_synthesis_with_extra_imports_accepts_non_cutoff_reason(
    index, finish_reason
):
    models = FullyEmbeddedPipelineModels()
    _seed_pipeline(index, models, [20_000])
    _add_pipeline_import(index, models, embedded=True)
    text = "This answer draws on both the original and the imported source. " * 4
    models.synthesis_replies["single"] = LLMResponse(text, 30, "test", finish_reason)

    result = await _code_research(index, models)

    (call,) = models.synthesis_calls
    assert _IMPORT_TEXT in call.prompt
    assert result["answer"].startswith(text.strip())
    assert result["metadata"]["sources"]["files"] == ["A.php", "Z.php"]


@pytest.mark.parametrize("fits", [False, True], ids=["unplaced", "placed"])
async def test_synthesis_refusal_is_raised_after_at_most_one_retry(index, fits):
    models = PipelineModels()
    _seed_pipeline(index, models, [20_000 if fits else 50_000])
    _add_pipeline_import(index, models)
    models.refuse = "all"

    with pytest.raises(RuntimeError, match="synthesis refused"):
        await _code_research(index, models)

    assert len(models.synthesis_calls) == (2 if fits else 1)
    assert (_IMPORT_TEXT in models.synthesis_calls[0].prompt) is fits
    assert _IMPORT_TEXT not in models.synthesis_calls[-1].prompt


async def test_cancelled_synthesis_is_not_retried(index):
    models = PipelineModels()
    _seed_pipeline(index, models, [20_000])
    _add_pipeline_import(index, models)
    models.refuse = "cancel"

    with pytest.raises(asyncio.CancelledError):
        await _code_research(index, models)

    (attempt,) = models.synthesis_calls
    assert _IMPORT_TEXT in attempt.prompt
