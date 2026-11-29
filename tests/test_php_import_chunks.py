"""PHP import chunks contain declarations, never executable code bodies."""

import pytest

from chunkhound.core.types.common import ChunkType, Language
from chunkhound.parsers.parser_factory import ParserFactory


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
            [r"namespace App\X", "use App\\A;\nuse App\\B;"],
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
