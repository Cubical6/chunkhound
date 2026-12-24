"""PHP import chunks contain declarations, never executable code bodies."""

from pathlib import Path

import pytest

from chunkhound.core.types.common import ChunkType, FileId, Language
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.utils.normalization import normalize_content


@pytest.mark.parametrize(
    ("source", "import_ranges", "import_code", "import_metadata", "body_code"),
    [
        pytest.param(
            r"""<?php
namespace App\X;
use App\A;
use App\B;
class C {
    public function first() {
        return new A();
    }
    public function second() {
        return new B();
    }
}
""",
            [(2, 4)],
            ["namespace App\\X;\nuse App\\A;\nuse App\\B;"],
            [("namespace", r"App\X")],
            ["return new A();", "return new B();"],
            id="file-scoped-namespace",
        ),
        pytest.param(
            r"""<?php
namespace App\X {
    use App\A;
    use App\B;
    class C {
        public function first() {
            return new A();
        }
        public function second() {
            return new B();
        }
    }
}
""",
            [(2, 2), (3, 4)],
            [r"namespace App\X", "use App\\A;\n    use App\\B;"],
            [("namespace", r"App\X"), ("use", None)],
            ["return new A();", "return new B();"],
            id="braced-namespace",
        ),
        pytest.param(
            r"""<?php
namespace App\X {
    use App\A;
    function first() { return new A(); }
}
namespace
App\Y {
    use App\B;
    function second() { return new B(); }
}
""",
            [(2, 2), (3, 3), (6, 7), (8, 8)],
            [r"namespace App\X", r"use App\A;", "namespace\nApp\\Y", r"use App\B;"],
            [
                ("namespace", r"App\X"),
                ("use", None),
                ("namespace", r"App\Y"),
                ("use", None),
            ],
            ["return new A();", "return new B();"],
            id="two-braced-namespaces",
        ),
        pytest.param(
            r"""<?php
namespace {
    use App\A;
    function globalFunction() { return new A(); }
}
""",
            [(2, 2), (3, 3)],
            ["namespace", r"use App\A;"],
            [("namespace", None), ("use", None)],
            ["return new A();"],
            id="braced-global-namespace",
        ),
        pytest.param(
            r"""<?php
namespace App\X;
use App\{
    A, B
};
use function App\calculate;
use const App\LIMIT;
class C {
    public function run() {
        return calculate(LIMIT);
    }
}
""",
            [(2, 7)],
            [
                "namespace App\\X;\nuse App\\{\n    A, B\n};\n"
                "use function App\\calculate;\nuse const App\\LIMIT;"
            ],
            [("namespace", r"App\X")],
            ["return calculate(LIMIT);"],
            id="grouped-function-and-const-imports",
        ),
        pytest.param(
            r"""<?php
namespace App\X;
use App\SharedTrait;
class C {
    use SharedTrait;
    public function run($x) {
        $callback = function () use ($x) {
            return $x + 1;
        };
        return $callback();
    }
}
""",
            [(2, 3)],
            ["namespace App\\X;\nuse App\\SharedTrait;"],
            [("namespace", r"App\X")],
            ["use SharedTrait;", "use ($x)", "return $x + 1;", "return $callback();"],
            id="trait-and-closure-use-are-code",
        ),
    ],
)
def test_php_import_chunks_exclude_code_bodies(
    tmp_path, source, import_ranges, import_code, import_metadata, body_code
):
    # parse_file is the factory-created parser entry point used by indexing.
    path = tmp_path / "imports.php"
    path.write_text(source)
    parser = ParserFactory().create_parser(Language.PHP)
    chunks = parser.parse_file(path, file_id=1)

    imports = [chunk for chunk in chunks if chunk.chunk_type == ChunkType.IMPORT]
    code_chunks = [chunk for chunk in chunks if chunk.chunk_type != ChunkType.IMPORT]
    assert [(chunk.start_line, chunk.end_line) for chunk in imports] == import_ranges
    assert [chunk.code for chunk in imports] == import_code
    for chunk, (import_type, namespace) in zip(imports, import_metadata, strict=True):
        assert chunk.metadata is not None
        assert chunk.metadata.get("import_type") == import_type
        assert chunk.metadata.get("namespace") == namespace
    for body in body_code:
        assert not any(body in chunk.code for chunk in imports)
        assert any(body in chunk.code for chunk in code_chunks)


def parse_php(source):
    return (
        ParserFactory()
        .create_parser(Language.PHP)
        .parse_content(normalize_content(source), Path("t.php"), FileId(1))
    )


@pytest.mark.parametrize(
    "second_name, second_use", [("B", r"Foo\Bar"), ("A", r"Y\Two")]
)
def test_php_namespace_imports_preserve_each_block(second_name, second_use):
    first_use = r"Foo\Bar" if second_name == "B" else r"X\One"
    chunks = parse_php(
        f"<?php\nnamespace A {{\nuse {first_use};\nfunction a(){{}}\n}}\n"
        f"namespace {second_name} {{\nuse {second_use};\nfunction b(){{}}\n}}"
    )
    imports = [c for c in chunks if c.chunk_type == ChunkType.IMPORT]
    assert [(c.start_line, c.end_line, c.code) for c in imports] == [
        (2, 2, "namespace A"),
        (3, 3, f"use {first_use};"),
        (6, 6, f"namespace {second_name}"),
        (7, 7, f"use {second_use};"),
    ]
    assert all(c.end_line <= 5 or c.start_line >= 6 for c in chunks)


def test_php_namespace_body_statements_are_indexed():
    statements = ["$x = compute();", '$y = require_once "x.php";', "return [1,2];"]
    chunks = parse_php("<?php\nnamespace A {\n" + "\n".join(statements) + "\n}")
    for line, statement in enumerate(statements, 3):
        assert any(
            c.chunk_type != ChunkType.IMPORT
            and c.start_line <= line <= c.end_line
            and statement in c.code
            for c in chunks
        )


def test_php_functions_do_not_merge_across_namespace_blocks():
    chunks = parse_php(
        "<?php\nnamespace A {\nfunction a(){}\n}\n"
        "namespace B {\nfunction b(){}\n}\n"
        "namespace C {\nfunction c(){}\n}"
    )
    for line, name in [(3, "a"), (6, "b"), (9, "c")]:
        assert any(
            c.start_line <= line <= c.end_line and f"function {name}()" in c.code
            for c in chunks
        )
    assert all(
        any(
            lo <= c.start_line <= c.end_line <= hi
            for lo, hi in [(2, 4), (5, 7), (8, 10)]
        )
        for c in chunks
    )


@pytest.mark.parametrize("whitespace", ["\t", "\n"])
def test_php_use_import_accepts_whitespace(whitespace):
    chunks = parse_php(f"<?php\nuse{whitespace}Foo\\Bar;")
    imports = [c for c in chunks if c.chunk_type == ChunkType.IMPORT]
    assert len(imports) == 1
    assert imports[0].symbol == "use_line_2"
