"""Import resolution contracts for database-relative file paths.

Deep research reads chunks whose ``file_path`` is project-relative. Dotted
imports must still resolve under the indexed root, and a target outside that
root must be skipped loudly rather than silently dropped.
"""

import io
from pathlib import Path

import pytest
from loguru import logger

from chunkhound.core.config.research_config import ResearchConfig
from chunkhound.core.utils import normalize_path_for_lookup
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.services.research.shared.import_resolution_helper import (
    resolve_and_fetch_imports,
)
from chunkhound.services.research.shared.import_resolver import ImportResolverService


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Indexed project root holding a package with a relative import."""
    pkg = tmp_path / "root" / "chunkhound"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text(
        "from .version import __version__\n", encoding="utf-8"
    )
    (pkg / "version.py").write_text('__version__ = "6.1.0"\n', encoding="utf-8")
    return tmp_path / "root"


@pytest.fixture
def resolver() -> ImportResolverService:
    return ImportResolverService(ParserFactory())


class FakeProvider:
    """Serves chunks for the files a test declares as indexed."""

    def __init__(self, base_dir: Path, indexed: dict[str, str]):
        self._base_dir = base_dir
        self._indexed = indexed

    def get_base_directory(self) -> Path:
        return self._base_dir

    def get_file_by_path(self, relative_path: str, as_model: bool = False):
        # Real providers normalize separators before the lookup; without this
        # the fake rejects the Windows-style paths the resolver produces.
        lookup_path = normalize_path_for_lookup(relative_path, self._base_dir)
        if lookup_path not in self._indexed:
            return None
        return {"id": lookup_path}

    def get_chunks_by_file_id(self, file_id: str, as_model: bool = False):
        code = self._indexed[file_id]
        return [
            {
                "file_id": file_id,
                "code": code,
                "start_line": 1,
                "end_line": len(code.splitlines()),
            }
        ]


class FakeDatabaseServices:
    def __init__(self, base_dir: Path, indexed: dict[str, str]):
        self.provider = FakeProvider(base_dir, indexed)


@pytest.fixture
def db_services(root: Path) -> FakeDatabaseServices:
    return FakeDatabaseServices(
        root, {"chunkhound/version.py": '__version__ = "6.1.0"'}
    )


async def test_dotted_import_from_database_path_resolves_under_root(root, resolver):
    """A project-relative source file resolves its dotted import inside the root."""
    content = (root / "chunkhound" / "__init__.py").read_text(encoding="utf-8")

    resolved = await resolver.resolve_imports("chunkhound/__init__.py", content, root)

    assert resolved == [root / "chunkhound" / "version.py"]


async def test_dotted_import_from_absolute_path_still_resolves(root, resolver):
    """Anchoring must not change behaviour for callers passing absolute paths."""
    source = root / "chunkhound" / "__init__.py"

    resolved = await resolver.resolve_imports(
        str(source), source.read_text(encoding="utf-8"), root
    )

    assert resolved == [source.parent / "version.py"]


@pytest.mark.parametrize("path_filter", [None, "", "   "])
async def test_dotted_import_chunks_are_fetched(
    root, resolver, db_services, path_filter
):
    chunks = [{"file_path": "chunkhound/__init__.py", "content": "from .version"}]

    result = await resolve_and_fetch_imports(
        chunks, resolver, db_services, ResearchConfig(), path_filter=path_filter
    )

    assert [c["file_path"] for c in result] == ["chunkhound/version.py"]
    assert result[0]["rerank_score"] == 0.3
    assert result[0]["content"] == result[0]["code"] == '__version__ = "6.1.0"'


def _index_files(root: Path, paths: list[str]) -> FakeDatabaseServices:
    """Create source files and make their code available through the database."""
    indexed = dict.fromkeys(paths, "value = 1")
    for path, code in indexed.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(code, encoding="utf-8")
    return FakeDatabaseServices(root, indexed)


def _write_imports(source: Path, targets: list[str]) -> None:
    """Write explicit path imports for targets that need not be module names."""
    source.write_text(
        "".join(
            f'import value{i} from "./{path}";\n' for i, path in enumerate(targets)
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("path", "path_filter", "matches"),
    [
        ("app/src/in.py", "src/", True),
        ("src/in.py", "/src", True),
        ("src2/in.py", "src", False),
        ("src/in.py", "src/in.py", True),
    ],
    ids=["nested-directory", "leading-slash", "directory-boundary", "file"],
)
async def test_import_path_filter_matches_search(
    tmp_path, resolver, path, path_filter, matches
):
    db_services = _index_files(tmp_path, [path])
    _write_imports(tmp_path / "main.js", [path])

    result = await resolve_and_fetch_imports(
        [{"file_path": "main.js"}],
        resolver,
        db_services,
        ResearchConfig(),
        path_filter=path_filter,
    )

    assert [c["file_path"] for c in result] == ([path] if matches else [])


async def test_import_filters_before_applying_file_limit(tmp_path, resolver):
    paths = [f"other/dep{i}.py" for i in range(10)] + ["src/in.py"]
    db_services = _index_files(tmp_path, paths)
    _write_imports(tmp_path / "main.js", paths)

    result = await resolve_and_fetch_imports(
        [{"file_path": "main.js"}],
        resolver,
        db_services,
        ResearchConfig(import_resolution_max_files=10),
        path_filter="src/",
    )

    assert [c["file_path"] for c in result] == ["src/in.py"]


async def test_import_file_limit_is_shared_across_sources(tmp_path, resolver):
    paths = [f"src/dep{i}.py" for i in range(4)]
    db_services = _index_files(tmp_path, paths)
    _write_imports(tmp_path / "first.js", paths[:2])
    _write_imports(tmp_path / "second.js", paths[2:])

    result = await resolve_and_fetch_imports(
        [{"file_path": "first.js"}, {"file_path": "second.js"}],
        resolver,
        db_services,
        ResearchConfig(import_resolution_max_files=3),
        path_filter="src/",
    )

    assert len({c["file_path"] for c in result}) == 3


async def test_import_rejects_forbidden_path_filter(root, resolver, db_services):
    with pytest.raises(
        ValueError, match=r"Path filter contains forbidden pattern: \.\."
    ):
        await resolve_and_fetch_imports(
            [{"file_path": "chunkhound/__init__.py"}],
            resolver,
            db_services,
            ResearchConfig(),
            path_filter="../x",
        )


@pytest.mark.parametrize("path_filter", [None, "chunkhound/"])
async def test_import_escaping_root_warns_without_using_limit(
    tmp_path, root, resolver, db_services, path_filter
):
    (tmp_path / "outside.py").write_text("thing = 1\n", encoding="utf-8")
    (root / "chunkhound" / "escape.py").write_text(
        "from ...outside import thing\nfrom .version import __version__\n",
        encoding="utf-8",
    )
    chunks = [{"file_path": "chunkhound/escape.py", "content": "from ...outside"}]

    buf = io.StringIO()
    sink = logger.add(buf, level="WARNING")
    try:
        result = await resolve_and_fetch_imports(
            chunks,
            resolver,
            db_services,
            ResearchConfig(import_resolution_max_files=1),
            path_filter=path_filter,
        )
    finally:
        logger.remove(sink)

    assert [c["file_path"] for c in result] == ["chunkhound/version.py"]
    warnings = [line for line in buf.getvalue().splitlines() if "outside.py" in line]
    assert len(warnings) == 1
    assert "Skipping import" in warnings[0]


async def test_import_escaping_root_never_fetches_chunks(tmp_path, root, resolver):
    """Without a path filter the escaping target still cannot reach the database."""
    (tmp_path / "outside.py").write_text("thing = 1\n", encoding="utf-8")
    (root / "chunkhound" / "escape.py").write_text(
        "from ...outside import thing\n", encoding="utf-8"
    )
    db_services = FakeDatabaseServices(root, {"../outside.py": "thing = 1"})
    chunks = [{"file_path": "chunkhound/escape.py", "content": "from ...outside"}]

    buf = io.StringIO()
    sink = logger.add(buf, level="WARNING")
    try:
        result = await resolve_and_fetch_imports(
            chunks, resolver, db_services, ResearchConfig()
        )
    finally:
        logger.remove(sink)

    assert result == []
    assert "outside.py" in buf.getvalue()
