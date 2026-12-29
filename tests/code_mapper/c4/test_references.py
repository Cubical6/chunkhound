"""Static evidence is complete, binding-based, and safe on damaged source."""

import json
from pathlib import Path

import pytest

from chunkhound.code_mapper.c4.files import list_scope_files
from chunkhound.code_mapper.c4.model import ReferenceKind, ReferenceStatus
from chunkhound.code_mapper.c4.references import scan_references
from chunkhound.core.config.config import Config
from chunkhound.core.config.indexing_config import IndexingConfig


@pytest.mark.asyncio
async def test_static_reference_rules(fixture_repo: Path) -> None:
    sources = {
        "rules.py": (
            "from shop.payments import PaymentGateway as Gateway\n"
            "from shop.storage import Storage\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from shop.storage import OrderRecord\n"
            "class Checkout(Gateway):\n"
            "    record: OrderRecord\n"
            "Gateway()\n"
            "unknown()\n"
        ),
        "public.py": "from shop.storage import Storage\n__all__ = ['Storage']\n",
        "unused.py": "from shop.storage import Storage\n",
        "client.php": (
            "<?php\nuse Vendor\\Client\\Gateway as Remote;\n"
            "require('./admin/src/Base.php');\n"
            "class Client extends Remote {}\nnew Remote();\n"
        ),
        "worker.go": 'package main\nimport "local"\nfunc main() { local.Run() }\n',
        "local/local.go": "package local\nfunc Run() {}\n",
    }
    for name, content in sources.items():
        path = fixture_repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    files = [
        "rules.py",
        "public.py",
        "unused.py",
        "client.php",
        "worker.go",
        "shop/__init__.py",
        "shop/payments.py",
        "web/src/index.ts",
    ]
    scan = await scan_references(project_root=fixture_repo, files=files)
    rows = [(r.from_file, r.line, r.to, r.kind, r.status) for r in scan.references]
    assert ("rules.py", 1, "shop/payments.py", "import", "counts") in rows
    assert ("rules.py", 2, "shop/storage.py", "import", "unused") in rows
    assert ("rules.py", 5, "shop/storage.py", "import", "type_only") in rows
    assert ("rules.py", 6, "shop/payments.py", "inherit", "counts") in rows
    assert ("rules.py", 8, "shop/payments.py", "call", "counts") in rows
    assert ("public.py", 1, "shop/storage.py", "import", "counts") in rows
    assert ("unused.py", 1, "shop/storage.py", "import", "unused") in rows
    assert ("shop/__init__.py", 3, "shop/orders.py", "import", "counts") in rows
    assert ("shop/payments.py", 3, "package:requests", "import", "counts") in rows
    assert ("shop/payments.py", 8, "package:requests", "call", "counts") in rows
    assert ("web/src/index.ts", 1, "web/src/api.ts", "import", "counts") in rows
    assert ("web/src/index.ts", 2, "web/src/api.ts", "import", "type_only") in rows
    assert ("web/src/index.ts", 6, "web/src/api.ts", "call", "counts") in rows
    assert ("client.php", 2, "package:Vendor\\Client", "import", "counts") in rows
    assert ("client.php", 3, "admin/src/Base.php", "import", "counts") in rows
    assert ("client.php", 4, "package:Vendor\\Client", "inherit", "counts") in rows
    assert ("client.php", 5, "package:Vendor\\Client", "call", "counts") in rows
    assert ("worker.go", 2, "local/local.go", "import", "counts") in rows
    assert len(scan.references) == 18
    assert scan.imports_only_files == frozenset({"worker.go"})
    assert scan.external_sites == {
        "requests": [("shop/payments.py", 3)],
        "Vendor\\Client": [("client.php", 2)],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "rows", "external"),
    [
        pytest.param(
            "use Demo\\{Task, Missing};\nMissing::run();\nTask::run();\n",
            [
                (2, "package:Demo\\Missing", "import", "counts"),
                (2, "src/Task.php", "import", "counts"),
                (3, "package:Demo\\Missing", "call", "counts"),
                (4, "src/Task.php", "call", "counts"),
            ],
            ["Demo\\Missing"],
            id="group-hit-and-miss",
        ),
        pytest.param(
            "use Demo\\Task, Other\\Missing;\nMissing::run();\nTask::run();\n",
            [
                (2, "package:Other\\Missing", "import", "counts"),
                (2, "src/Task.php", "import", "counts"),
                (3, "package:Other\\Missing", "call", "counts"),
                (4, "src/Task.php", "call", "counts"),
            ],
            ["Other\\Missing"],
            id="comma-hit-and-miss",
        ),
        pytest.param(
            "use Demo\\{Task as Run, Missing as Gone};\nRun::run();\n",
            [
                (2, "package:Demo\\Missing", "import", "unused"),
                (2, "src/Task.php", "import", "counts"),
                (3, "src/Task.php", "call", "counts"),
            ],
            ["Demo\\Missing"],
            id="unused-alias",
        ),
        pytest.param(
            "use Demo\\{Task as Run};\nRun::run();\n",
            [
                (2, "src/Task.php", "import", "counts"),
                (3, "src/Task.php", "call", "counts"),
            ],
            [],
            id="single-item-group",
        ),
        pytest.param(
            "use function A\\f, B\\g;\n",
            [
                (2, "package:A\\f", "import", "unused"),
                (2, "package:B\\g", "import", "unused"),
            ],
            ["A\\f", "B\\g"],
            id="function-list",
        ),
        pytest.param(
            "use function A\\f;\n",
            [(2, "package:A\\f", "import", "unused")],
            ["A\\f"],
            id="unchanged-single-function",
        ),
    ],
)
async def test_php_import_bindings_keep_independent_evidence(
    tmp_path: Path,
    body: str,
    rows: list[tuple[int, str, ReferenceKind, ReferenceStatus]],
    external: list[str],
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "Task.php").write_text("<?php class Task {}", encoding="utf-8")
    (tmp_path / "composer.json").write_text(
        json.dumps({"autoload": {"psr-4": {"Demo\\": "src/"}}}), encoding="utf-8"
    )
    (tmp_path / "entry.php").write_text("<?php\n" + body, encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=["entry.php"])

    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == rows
    assert scan.external_sites == {key: [("entry.php", 2)] for key in external}


@pytest.mark.asyncio
async def test_unparsable_file_does_not_abort(fixture_repo: Path) -> None:
    (fixture_repo / "bytes.py").write_bytes(b"\xff\xfe\n")
    (fixture_repo / "broken.py").write_text(
        "from shop.storage import Storage\nclass Broken(\nStorage()\n",
        encoding="utf-8",
    )
    scan = await scan_references(
        project_root=fixture_repo,
        files=["bytes.py", "broken.py", "shop/__init__.py"],
    )
    assert [(r.from_file, r.line, r.kind) for r in scan.references] == [
        ("broken.py", 1, "import"),
        ("shop/__init__.py", 3, "import"),
    ]
    assert scan.imports_only_files == frozenset({"broken.py"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            '// export * from "./dep.js";\nexport * from "./dep.js";\n',
            [(2, "dep.js")],
            id="commented-re-export",
        ),
        pytest.param(
            '// import a from "./dep.js";\nimport a from "./dep.js";\n',
            [(2, "dep.js")],
            id="commented-import",
        ),
        pytest.param(
            '// const a = require("./dep.js");\nconst a = require("./dep.js");\n',
            [(2, "dep.js")],
            id="commented-require",
        ),
        pytest.param(
            'import b from "./b.js";\nexport * from "./dep.js";\n',
            [(1, "b.js"), (2, "dep.js")],
            id="import-and-re-export",
        ),
    ],
)
async def test_js_import_references_cite_statement_lines(
    tmp_path: Path, content: str, expected: list[tuple[int, str]]
) -> None:
    (tmp_path / "barrel.js").write_text(content, encoding="utf-8")
    (tmp_path / "dep.js").touch()
    (tmp_path / "b.js").touch()

    scan = await scan_references(project_root=tmp_path, files=["barrel.js"])

    assert [(r.line, r.to) for r in scan.references if r.kind == "import"] == expected


@pytest.mark.asyncio
async def test_repeated_imports_are_not_truncated(fixture_repo: Path) -> None:
    (fixture_repo / "many.py").write_text(
        "from shop.storage import Storage\n" * 1101, encoding="utf-8"
    )
    scan = await scan_references(project_root=fixture_repo, files=["many.py"])
    assert [r.line for r in scan.references] == list(range(1, 1102))


def test_scope_files_respect_indexing_without_a_ceiling(fixture_repo: Path) -> None:
    scope = fixture_repo / "uncapped"
    scope.mkdir()
    for index in range(1101):
        (scope / f"source_{index}.py").touch()
    (scope / "excluded.py").touch()
    (scope / "ignored.py").touch()
    (scope / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
    config = Config.model_construct(indexing=IndexingConfig(exclude=["excluded.py"]))
    files = list_scope_files(scope_path=scope, project_root=fixture_repo, config=config)
    assert set(files) == {f"uncapped/source_{index}.py" for index in range(1101)}


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["js", "jsx", "ts", "tsx"])
async def test_aliases_keep_their_own_targets(fixture_repo: Path, suffix: str) -> None:
    (fixture_repo / "aliases.py").write_text(
        "import shop.payments as payment, shop.storage as storage\n"
        "payment.load_gateway()\n"
        "storage.Storage()\n"
        "unbound.load_gateway()\n",
        encoding="utf-8",
    )
    script = f"aliases.{suffix}"
    (fixture_repo / script).write_text(
        "import {Base as Parent} from '@vendor/client/models';\n"
        "import * as api from './web/src/api';\n"
        "class Child extends Parent {}\n"
        "api.fetchOrders();\n"
        'const marker = "😀"; api.fetchOrders();\n'
        "unknown.fetchOrders();\n"
        "unknown().Parent();\n",
        encoding="utf-8",
    )
    scan = await scan_references(
        project_root=fixture_repo, files=["aliases.py", script]
    )
    assert [
        (r.from_file, r.line, r.to, r.kind, r.status) for r in scan.references
    ] == sorted(
        [
            ("aliases.py", 1, "shop/payments.py", "import", "counts"),
            ("aliases.py", 1, "shop/storage.py", "import", "counts"),
            ("aliases.py", 2, "shop/payments.py", "call", "counts"),
            ("aliases.py", 3, "shop/storage.py", "call", "counts"),
            (script, 1, "package:@vendor/client", "import", "counts"),
            (script, 2, "web/src/api.ts", "import", "counts"),
            (script, 3, "package:@vendor/client", "inherit", "counts"),
            (script, 4, "web/src/api.ts", "call", "counts"),
            (script, 5, "web/src/api.ts", "call", "counts"),
        ]
    )
