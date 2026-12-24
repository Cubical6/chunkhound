"""Local Composer resolution through the PHP mapping and research parser."""

import json
from pathlib import Path

import pytest

from chunkhound.parsers.mappings.php import PHPMapping
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.services.research.shared.import_resolver import ImportResolverService


def manifest(root: Path, mapping: dict) -> None:
    (root / "composer.json").write_text(
        json.dumps({"autoload": {"psr-4": mapping}}), encoding="utf-8"
    )


@pytest.fixture
def package(tmp_path: Path) -> Path:
    root = tmp_path / "pkg"
    (root / "src").mkdir(parents=True)
    (root / "src" / "Task.php").write_text("<?php class Task {}", encoding="utf-8")
    (root / "index.php").write_text("<?php\nuse Demo\\Task;\n", encoding="utf-8")
    manifest(root, {"Demo\\": "src/"})
    return root


async def test_research_resolves_use(package):
    source = package / "index.php"
    resolver = ImportResolverService(ParserFactory())
    assert await resolver.resolve_imports(
        "index.php", source.read_text(encoding="utf-8"), package
    ) == [package / "src" / "Task.php"]


def test_alias_and_order(package):
    (package / "lib").mkdir()
    (package / "lib" / "Task.php").touch()
    manifest(package, {"Demo\\": "", "Demo\\lib\\": ["missing", "src", "lib"]})
    assert PHPMapping().resolve_import_paths(
        r"use \Demo\lib\Task as Runner;", package, package / "index.php"
    ) == [package / "src" / "Task.php"]


@pytest.mark.parametrize(
    "text",
    [
        r"use demo\Task;",
        r"use function Demo\Task;",
        r"use Demo\{Task};",
        r"use Demo\Task, Demo\Other;",
        r"use Demo\Missing;",
    ],
)
def test_no_guessing(package, text):
    assert not PHPMapping().resolve_import_paths(text, package, package / "index.php")


@pytest.mark.parametrize("folder", ["../", "link/", "absolute"])
def test_reject_outside_package(package, folder):
    (package.parent / "Task.php").touch()
    if folder == "link/":
        try:
            (package / "link").symlink_to(package.parent, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
    if folder == "absolute":
        folder = str(package.parent)
    manifest(package, {"Demo\\": folder})
    assert not PHPMapping().resolve_import_paths(
        r"use Demo\Task;", package.parent, package / "index.php"
    )


@pytest.mark.parametrize("boundary", ["root", "git", "bad-json", "nested"])
def test_stop_at_package_boundary(package, boundary):
    nested = package / "nested"
    nested.mkdir()
    source = nested / "entry.php"
    source.touch()
    if boundary == "git":
        (nested / ".git").touch()
    if boundary == "bad-json":
        (nested / "composer.json").write_text("?", encoding="utf-8")
    if boundary == "nested":
        manifest(nested, {})
    root = nested if boundary == "root" else package
    assert not PHPMapping().resolve_import_paths(r"use Demo\Task;", root, source)
