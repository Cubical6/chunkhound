"""Contracts for searchable PHP enums and top-level statements."""

from pathlib import Path

import pytest

from chunkhound.core.types.common import ChunkType, FileId, Language
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.utils.normalization import normalize_content


def parse_php(source):
    return (
        ParserFactory()
        .create_parser(Language.PHP)
        .parse_content(normalize_content(source), Path("t.php"), FileId(1))
    )


@pytest.mark.parametrize(
    "prefix,suffix",
    [("", ""), ("namespace App;\n", ""), ("namespace App {\n", "\n}")],
)
def test_php_enum_and_method_are_searchable(prefix, suffix):
    chunks = parse_php(
        "<?php\n" + prefix + "enum Suit: string {\n"
        "    case Hearts = 'H';\n"
        "    public function label(): string { return 'x'; }\n"
        "}" + suffix
    )
    enums = [c for c in chunks if c.chunk_type == ChunkType.ENUM]
    assert len(enums) == 1
    assert enums[0].symbol == "Suit"
    assert "case Hearts = 'H';" in enums[0].code
    assert any(c.chunk_type == ChunkType.METHOD and c.symbol == "label" for c in chunks)
    assert not any(
        "enum Suit" in c.code for c in chunks if c.chunk_type == ChunkType.BLOCK
    )


@pytest.mark.parametrize("namespace", ["", "namespace App;\n"])
def test_php_top_level_statements_are_searchable_without_duplicates(namespace):
    source = (
        "<?php\n" + namespace + "declare(strict_types=1);\n"
        "use Foo\\Bar;\n"
        "// configuration\n"
        "$config = load_config();\n"
        "require_once 'bootstrap.php';\n"
        "if ($x) {\n"
        "    foo();\n"
        "    bar();\n"
        "}\n"
        "echo 'hi';\n"
        "define('LIMIT', 1);\n"
        "const SIZE = 2;\n"
        "function helper() { return 1; }\n"
        "class Example { public function value() { return 2; } }\n"
        "return [1, 2];\n"
        "?>\n<p>inline HTML</p>"
    )
    chunks = parse_php(source)
    for statement in (
        "$config = load_config();",
        "require_once 'bootstrap.php';",
        "declare(strict_types=1);",
        "if ($x)",
        "foo();",
        "echo 'hi';",
    ):
        assert any(statement in c.code for c in chunks), statement
    for excluded in ("<?php", "inline HTML"):
        assert not any(excluded in c.code for c in chunks)
    for text in source.splitlines():
        line_text = text.strip()
        # The class and its method intentionally overlap.
        if not any(ch.isalnum() for ch in line_text):
            continue
        if line_text.startswith("class Example"):
            continue
        # The merged namespace/import chunk includes the intervening declare line.
        allowed_count = (
            2 if namespace and line_text == "declare(strict_types=1);" else 1
        )
        assert sum(line_text in c.code for c in chunks) <= allowed_count, line_text
