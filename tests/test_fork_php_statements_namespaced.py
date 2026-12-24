"""Fork contracts for PHP statements in scripts and braced namespaces."""

from pathlib import Path

import pytest

from chunkhound.core.types.common import ChunkType, Language
from chunkhound.parsers.parser_factory import ParserFactory


def _parse(code: str):
    parser = ParserFactory().create_parser(Language.PHP)
    return parser.parse_content(code, Path("test.php"), file_id=1)


def test_braced_namespace_statement_uses_call_name():
    chunks = _parse("<?php\nnamespace A {\n    boot('ready');\n}\n")
    assert [c.symbol for c in chunks if c.chunk_type == ChunkType.BLOCK] == [
        'boot("ready")'
    ]


def test_braced_namespace_include_is_a_standalone_import():
    statement = "require 'x.php';"
    chunks = _parse(f"<?php\nnamespace A {{\n    use App\\Boot;\n    {statement}\n}}\n")
    (include,) = [c for c in chunks if statement in c.code]
    assert include.code == statement
    assert include.chunk_type == ChunkType.IMPORT
    assert include.symbol == "include_line_4"
    assert include.metadata is not None
    assert include.metadata.get("import_type") == "include"


def test_braced_namespace_printed_variable_is_not_indexed():
    chunks = _parse("<?php\nnamespace A {\n?>\n<h1><?= $title ?></h1>\n<?php\n}\n")
    assert [c.symbol for c in chunks] == ["namespace_A"]


@pytest.mark.parametrize(
    "statement", ["declare(strict_types=1);", "unset($x);", "global $x;", "exit(0);"]
)
def test_top_level_script_statement_is_indexed(statement):
    chunks = _parse(f"<?php\n{statement}\n")
    assert [(c.chunk_type, c.code) for c in chunks] == [(ChunkType.BLOCK, statement)]
