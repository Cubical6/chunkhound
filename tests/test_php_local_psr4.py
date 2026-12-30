"""Local Composer resolution through the PHP mapping and research parser."""

import json
from pathlib import Path

import pytest

from chunkhound.parsers.mappings.php import PHPMapping
from chunkhound.parsers.mappings.php_psr4 import (
    ClassUseResolution,
    resolve_class_use,
    resolve_class_use_details,
)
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
        r"use Demo\Missing;",
    ],
)
def test_no_guessing(package, text):
    assert not PHPMapping().resolve_import_paths(text, package, package / "index.php")


@pytest.mark.parametrize("text", [r"use Demo\{Task};", r"use Demo\Task, Demo\Other;"])
def test_resolves_each_class_without_guessing(package: Path, text: str) -> None:
    paths = PHPMapping().resolve_import_paths(text, package, package / "index.php")

    assert paths == [package / "src" / "Task.php"]


@pytest.mark.parametrize("ending", [";", ""], ids=["semicolon", "implicit-end"])
def test_resolve_class_use_accepts_group_without_semicolon(
    package: Path, ending: str
) -> None:
    other = package / "src" / "Other.php"
    other.touch()

    paths = resolve_class_use(
        r"use Demo\{Task, Other}" + ending, package, package / "index.php"
    )

    assert paths == [package / "src" / "Task.php", other]


@pytest.mark.parametrize(
    "text",
    [
        "use Demo\\{\n // A comma, and a brace } in a comment\n Other, Task as Run,\n"
        " Task as Again\n};",
        r"use Demo\Other, Demo\Task as Run, Demo\Task as Again;",
        r"use Demo\{Other, Task,};",
        r"use \Demo\{Other, Task};",
    ],
    ids=["multiline-group", "comma-list", "trailing-comma", "leading-backslash"],
)
async def test_research_resolves_split_imports_in_source_order(
    package: Path, text: str
) -> None:
    other = package / "src" / "Other.php"
    other.write_text("<?php class Other {}", encoding="utf-8")
    source = package / "index.php"
    source.write_text(f"<?php\n{text}\n", encoding="utf-8")
    resolver = ImportResolverService(ParserFactory())

    paths = await resolver.resolve_imports(
        "index.php", source.read_text(encoding="utf-8"), package
    )

    assert paths == [other, package / "src" / "Task.php"]


@pytest.mark.parametrize(
    ("text", "today", "new", "missed"),
    [
        (r"use \Demo\Task as Run;", ("Task.php",), (), ()),
        (r"use Demo\{Task, Missing};", (), ("Task.php",), (r"Demo\Missing",)),
        (r"use Demo\Task, Demo\Other;", (), ("Task.php", "Other.php"), ()),
        (r"use Demo\{Missing, Absent};", (), (), (r"Demo\Missing", r"Demo\Absent")),
        (r"use Legacy_Task;", (), (), ("Legacy_Task",)),
        (r"use function Demo\Task, Demo\Other;", (), (), ()),
        (r"use const Demo\Task;", (), (), ()),
    ],
)
def test_resolution_distinguishes_legacy_new_and_missed(
    package: Path,
    text: str,
    today: tuple[str, ...],
    new: tuple[str, ...],
    missed: tuple[str, ...],
) -> None:
    (package / "src" / "Other.php").touch()
    expected = ClassUseResolution(
        tuple(package / "src" / name for name in today),
        tuple(package / "src" / name for name in new),
        missed,
    )

    result = resolve_class_use_details(text, package, package / "index.php")

    assert result == expected


@pytest.mark.parametrize("manifest_text", [None, "{"], ids=["missing", "broken"])
async def test_unusable_manifest_leaves_every_class_unresolved(
    package: Path, manifest_text: str | None
) -> None:
    if manifest_text is None:
        (package / "composer.json").unlink()
    else:
        (package / "composer.json").write_text(manifest_text, encoding="utf-8")
    text = r"use Demo\{Task, Missing};"
    source = package / "index.php"
    source.write_text(f"<?php\n{text}\n", encoding="utf-8")
    resolver = ImportResolverService(ParserFactory())

    paths = await resolver.resolve_imports(
        "index.php", source.read_text(encoding="utf-8"), package
    )

    assert paths == []
    assert resolve_class_use_details(text, package, source) == ClassUseResolution(
        missed=(r"Demo\Task", r"Demo\Missing")
    )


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
