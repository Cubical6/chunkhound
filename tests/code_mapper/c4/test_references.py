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
        pytest.param(
            "use Demo\\Task; use Lib\\{function f as Task}; Task::run();\n",
            [
                (2, "package:Lib\\f", "import", "unused"),
                (2, "src/Task.php", "call", "counts"),
                (2, "src/Task.php", "import", "counts"),
            ],
            ["Lib\\f"],
            id="same-alias-different-kind",
        ),
        pytest.param(
            "use Demo\\{Task, Missing}; \\Other\\Task::run();\n",
            [
                (2, "package:Demo\\Missing", "import", "unused"),
                (2, "src/Task.php", "import", "unused"),
            ],
            ["Demo\\Missing"],
            id="qualified-name-not-group-alias",
        ),
        pytest.param(
            "/* café */ use Demo\\{\n Task as Run,\n Missing as Gone\n};Run::run();\n",
            [
                (2, "package:Demo\\Missing", "import", "unused"),
                (2, "src/Task.php", "import", "counts"),
                (5, "src/Task.php", "call", "counts"),
            ],
            ["Demo\\Missing"],
            id="multiline-group-after-multibyte-comment",
        ),
        pytest.param(
            "use Demo\\Task; use Other\\Foo; Foo::Task();\n",
            [
                (2, "package:Other\\Foo", "call", "counts"),
                (2, "package:Other\\Foo", "import", "counts"),
                (2, "src/Task.php", "import", "unused"),
            ],
            ["Other\\Foo"],
            id="only-scoped-receiver-binds",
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

    assert all(
        r.from_file == "entry.php" and r.relation is None for r in scan.references
    )
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == rows
    assert scan.external_sites == {key: [("entry.php", 2)] for key in external}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entry", "body", "other_files", "rows", "external"),
    [
        pytest.param(
            "a.php",
            "use N\\Task; Task::run();",
            {"z.php": "<?php namespace n; class tAsk {}"},
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="importer-first-case-folded-namespace",
        ),
        pytest.param(
            "z.php",
            "use N\\Task; class Child extends Task {}",
            {"a.php": "<?php namespace N; class Task {}"},
            [(2, "a.php", "import", "counts"), (2, "a.php", "inherit", "counts")],
            {},
            id="importer-last",
        ),
        pytest.param(
            "a.php",
            "use N\\{Contract, Mixin, State};\n"
            "class Child implements Contract { use Mixin; }\nState::Ready;",
            {
                "contract.php": "<?php namespace N; interface Contract {}",
                "mixin.php": "<?php namespace N; trait Mixin {}",
                "state.php": "<?php namespace N; enum State { case Ready; }",
            },
            [
                (2, "contract.php", "import", "counts"),
                (2, "mixin.php", "import", "counts"),
                (2, "state.php", "import", "counts"),
                (3, "contract.php", "inherit", "counts"),
            ],
            {},
            id="interface-trait-enum",
        ),
        pytest.param(
            "a.php",
            "use N\\{Task, Local, Missing};\nTask::run();\n"
            "class Child extends Task {}\nLocal::run();",
            {
                "b.php": "<?php namespace N; class Task {} class Local {}",
                "c.php": "<?php namespace N; class Task {}",
            },
            [
                (2, "b.php", "import", "counts"),
                (2, "package:N\\Missing", "import", "unused"),
                (5, "b.php", "call", "counts"),
            ],
            {"N\\Missing": [("a.php", 2)]},
            id="ambiguous-class-has-no-evidence",
        ),
        pytest.param(
            "a.php",
            "use N\\Task; Task::run();",
            {
                "b.php": "<?php namespace N; class Task {}",
                "c.php": "<?php namespace N; try { class Task {} } finally {}",
            },
            [],
            {},
            id="file-scope-try-declaration-makes-import-ambiguous",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php namespace P; function f() { class Remote {} }",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [],
            {},
            id="function-declaration-makes-import-ambiguous",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php namespace P; f(function () { class Remote {} });",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [],
            {},
            id="closure-argument-declaration-makes-import-ambiguous",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {"y.php": "<?php namespace P; function f() { class Remote {} }"},
            [(2, "y.php", "call", "counts"), (2, "y.php", "import", "counts")],
            {},
            id="unique-function-declaration",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {"y.php": "<?php namespace P; f(function () { class Remote {} });"},
            [(2, "y.php", "call", "counts"), (2, "y.php", "import", "counts")],
            {},
            id="unique-closure-argument-declaration",
        ),
        pytest.param(
            "a.php",
            "use N\\Task; new Task();",
            {"z.php": "<?php echo 'Task';"},
            [
                (2, "package:N\\Task", "call", "counts"),
                (2, "package:N\\Task", "import", "counts"),
            ],
            {"N\\Task": [("a.php", 2)]},
            id="no-declaration-in-scan",
        ),
        pytest.param(
            "a.php",
            "use N\\Task; new Task();",
            {
                "b.php": "<?php namespace N; class Task {}",
                "src/Task.php": "<?php namespace N; class Task {}",
                "composer.json": '{"autoload": {"psr-4": {"N\\\\": "src/"}}}',
            },
            [
                (2, "src/Task.php", "call", "counts"),
                (2, "src/Task.php", "import", "counts"),
            ],
            {},
            id="composer-wins-over-scanned-ambiguity",
        ),
        pytest.param(
            "a.php",
            "namespace App;\nQ\\f();\nuse P\\Q;",
            {},
            [(4, "package:P\\Q", "import", "counts")],
            {"P\\Q": [("a.php", 4)]},
            id="qualified-call-before-import",
        ),
        pytest.param(
            "a.php",
            "namespace App;\nnew Task();\nuse P\\Q\\Task;",
            {},
            [(4, "package:P\\Q", "import", "counts")],
            {"P\\Q": [("a.php", 4)]},
            id="constructor-before-import",
        ),
        pytest.param(
            "a.php",
            "namespace App;\nf();\nuse function P\\f;",
            {},
            [(4, "package:P\\f", "import", "counts")],
            {"P\\f": [("a.php", 4)]},
            id="function-before-import",
        ),
        pytest.param(
            "a.php",
            "namespace App;\nclass X extends Task {}\nuse P\\Q\\Task;",
            {},
            [(4, "package:P\\Q", "import", "counts")],
            {"P\\Q": [("a.php", 4)]},
            id="inheritance-before-import",
        ),
        pytest.param(
            "a.php",
            "use P\\Q; new Q\\Task();",
            {},
            [
                (2, "package:P\\Q", "call", "counts"),
                (2, "package:P\\Q", "import", "counts"),
            ],
            {"P\\Q": [("a.php", 2)]},
            id="qualified-constructor-after-import-on-same-line",
        ),
        pytest.param(
            "a.php",
            "/* café */ f(); use function P\\f;f();",
            {},
            [
                (2, "package:P\\f", "call", "counts"),
                (2, "package:P\\f", "import", "counts"),
            ],
            {"P\\f": [("a.php", 2)]},
            id="only-adjacent-function-after-import-on-same-line",
        ),
        pytest.param(
            "a.php",
            "use P\\Q;\nnew Q();\nnew Q\\Task();",
            {
                "src/Q.php": "<?php namespace P; class Q {}",
                "composer.json": '{"autoload": {"psr-4": {"P\\\\": "src/"}}}',
            },
            [(2, "src/Q.php", "import", "counts"), (3, "src/Q.php", "call", "counts")],
            {},
            id="namespace-prefix-does-not-bind-to-composer-file",
        ),
        pytest.param(
            "a.php",
            "use P\\Q;\nnew Q\\Task();",
            {
                "src/Q/Task.php": "<?php namespace P\\Q; class Task {}",
                "composer.json": '{"autoload": {"psr-4": {"P\\\\": "src/"}}}',
            },
            [
                (2, "package:P\\Q", "import", "counts"),
                (3, "package:P\\Q", "call", "counts"),
            ],
            {"P\\Q": [("a.php", 2)]},
            id="namespace-alias-does-not-resolve-qualified-class-itself",
        ),
        pytest.param(
            "a.php",
            "use function P\\Q;\nQ\\f();",
            {},
            [(2, "package:P\\Q", "import", "unused")],
            {"P\\Q": [("a.php", 2)]},
            id="namespace-prefix-does-not-use-function-import",
        ),
        pytest.param(
            "a.php",
            "use P\\Q\\Task;\nfunction Task() {}",
            {},
            [(2, "package:P\\Q", "import", "unused")],
            {"P\\Q": [("a.php", 2)]},
            id="function-declaration-does-not-use-class-import",
        ),
        pytest.param(
            "a.php",
            "use P\\Q as R;\nR\\f();",
            {},
            [
                (2, "package:P\\Q", "import", "counts"),
                (3, "package:P\\Q", "call", "counts"),
            ],
            {"P\\Q": [("a.php", 2)]},
            id="explicit-namespace-alias-keeps-original-package",
        ),
        pytest.param(
            "a.php",
            "use function N\\Task; use const N\\VALUE; Task(); echo VALUE;",
            {"z.php": "<?php namespace N; class Task {} class VALUE {}"},
            [
                (2, "package:N\\Task", "call", "counts"),
                (2, "package:N\\Task", "import", "counts"),
                (2, "package:N\\VALUE", "import", "counts"),
            ],
            {"N\\Task": [("a.php", 2)], "N\\VALUE": [("a.php", 2)]},
            id="function-and-const-do-not-use-class-declarations",
        ),
        pytest.param(
            "a.php",
            "use Broken\\Thing as ;\nThing::run();\nuse Other\\Working;\nWorking();",
            {},
            [
                (2, "package:Broken\\Thing", "import", "unused"),
                (4, "package:Other\\Working", "import", "counts"),
            ],
            {"Broken\\Thing": [("a.php", 2)], "Other\\Working": [("a.php", 4)]},
            id="malformed-use-keeps-legacy-import-evidence-only",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php __halt_compiler(); namespace P; "
                "function f() { class Remote {} }",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="halt-ignores-nested-declaration-in-data",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php __halt_compiler(); namespace P; class Remote {}",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="halt-ignores-top-level-declaration-in-data",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php namespace P; __HALT_COMPILER(); class Remote {}",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="uppercase-halt-in-semicolon-namespace",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "y.php": "<?php namespace P; __halt_compiler() ?>\n"
                "<?php class Remote {}",
                "z.php": "<?php namespace P; class Remote {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="halt-terminated-by-closing-tag",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {"z.php": "<?php namespace P; class Remote {} __halt_compiler();"},
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="declaration-before-halt-counts",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {
                "z.php": "<?php namespace P; function f() { __halt_compiler(); } "
                "class Remote {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="nested-halt-does-not-limit-declaration-scan",
        ),
        pytest.param(
            "a.php",
            "__halt_compiler();\nuse P\\Remote; new Remote;",
            {"z.php": "<?php namespace P; class Remote {}"},
            [(3, "z.php", "call", "counts"), (3, "z.php", "import", "counts")],
            {},
            id="halt-keeps-import-and-usage-sites-in-data",
        ),
        pytest.param(
            "a.php",
            "use P\\Remote; new Remote;",
            {"z.php": "<?php namespace P; class Remote {} $x = ;"},
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="declaration-outside-error-counts",
        ),
        pytest.param(
            "a.php",
            "use N\\Task; Task::run();",
            {
                "b.php": b"<?php namespace N; class Task {}\xff",
                "z.php": "<?php namespace N; class Task {}",
            },
            [(2, "z.php", "call", "counts"), (2, "z.php", "import", "counts")],
            {},
            id="non-utf8-file-skipped-in-isolation",
        ),
    ],
)
async def test_php_class_imports_resolve_against_scanned_files(
    tmp_path: Path,
    entry: str,
    body: str,
    other_files: dict[str, str | bytes],
    rows: list[tuple[int, str, ReferenceKind, ReferenceStatus]],
    external: dict[str, list[tuple[str, int]]],
) -> None:
    for name, content in other_files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(
            content if isinstance(content, bytes) else content.encode("utf-8")
        )
    (tmp_path / entry).write_text("<?php\n" + body, encoding="utf-8")
    files = [entry, *(name for name in other_files if name.endswith(".php"))]

    scan = await scan_references(project_root=tmp_path, files=files)

    assert all(r.from_file == entry and r.relation is None for r in scan.references)
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == rows
    assert scan.external_sites == external


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "other_files", "rows", "external"),
    [
        pytest.param(
            "<?php use P\\Q\\{Task, Other} ?>\n<?php new Task ?>",
            {},
            [
                (1, "package:P\\Q", "import", "counts"),
                (1, "package:P\\Q", "import", "unused"),
                (2, "package:P\\Q", "call", "counts"),
            ],
            {"P\\Q": [("a.php", 1)]},
            id="group",
        ),
        pytest.param(
            "<?php use P\\Remote ?>\n<?php new Remote ?>",
            {"z.php": "<?php namespace P; class Remote {}"},
            [(1, "z.php", "import", "counts"), (2, "z.php", "call", "counts")],
            {},
            id="local-class",
        ),
        pytest.param(
            "<?php use function P\\f ?>\n<?php f();",
            {},
            [
                (1, "package:P\\f", "import", "counts"),
                (2, "package:P\\f", "call", "counts"),
            ],
            {"P\\f": [("a.php", 1)]},
            id="function",
        ),
        pytest.param(
            "<?php use P\\Q\\Task as Run // comment ?>\n<?php new Run ?>",
            {},
            [
                (1, "package:P\\Q", "import", "counts"),
                (2, "package:P\\Q", "call", "counts"),
            ],
            {"P\\Q": [("a.php", 1)]},
            id="aliased-class-with-line-comment",
        ),
    ],
)
async def test_php_closing_tag_terminates_import(
    tmp_path: Path,
    body: str,
    other_files: dict[str, str],
    rows: list[tuple[int, str, ReferenceKind, ReferenceStatus]],
    external: dict[str, list[tuple[str, int]]],
) -> None:
    for name, content in other_files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    (tmp_path / "a.php").write_text(body, encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=["a.php", *other_files])

    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == rows
    assert scan.external_sites == external


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("statement", "call", "line"),
    [
        pytest.param(r"USE V\W\Tosk;", "new Tosk;", 3, id="uppercase-class-use"),
        pytest.param(r"use /* x */ V\W\Tosk;", "new Tosk;", 3, id="block-comment"),
        pytest.param("use # x\nV\\W\\Tosk;", "new Tosk;", 4, id="hash-comment"),
        pytest.param(r"USE FUNCTION V\W\f;", "f();", 3, id="uppercase-function-use"),
    ],
)
async def test_php_external_package_uses_parsed_spelling(
    tmp_path: Path, statement: str, call: str, line: int
) -> None:
    (tmp_path / "a.php").write_text(f"<?php\n{statement}\n{call}", encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (2, "package:V\\W", "import", "counts"),
        (line, "package:V\\W", "call", "counts"),
    ]
    assert scan.external_sites == {"V\\W": [("a.php", 2)]}


@pytest.mark.asyncio
async def test_php_declarations_count_distinct_real_files_inside_project(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    entry = project / "a.php"
    entry.write_text("<?php use N\\{Task, Outside}; Task::run();", encoding="utf-8")
    local = project / "local.php"
    local.write_text("<?php namespace N; class Task {} class Task {}", encoding="utf-8")
    outside = tmp_path / "outside.php"
    outside.write_text("<?php namespace N; class Outside {}", encoding="utf-8")
    (project / "local-link.php").symlink_to(local)
    (project / "outside-link.php").symlink_to(outside)

    scan = await scan_references(
        project_root=project,
        files=["a.php", "local.php", "local-link.php", "outside-link.php"],
    )

    assert all(r.from_file == "a.php" and r.relation is None for r in scan.references)
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (1, "local.php", "call", "counts"),
        (1, "local.php", "import", "counts"),
        (1, "package:N\\Outside", "import", "unused"),
    ]
    assert scan.external_sites == {"N\\Outside": [("a.php", 1)]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "statuses", "usage"),
    [
        pytest.param(
            "Task::run();",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "call", "counts")],
            id="static-call",
        ),
        pytest.param(
            "new Task();",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "call", "counts")],
            id="constructor",
        ),
        pytest.param(
            "Task();",
            ("unused", "counts", "unused"),
            [(5, "package:Lib\\invoke", "call", "counts")],
            id="function-call",
        ),
        pytest.param(
            "class X extends Task {}",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="extends",
        ),
        pytest.param(
            "class X implements Task {}",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="implements",
        ),
        pytest.param(
            "$x = new class extends Task {};",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="anonymous-extends",
        ),
        pytest.param(
            "new class implements Task {};",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="anonymous-implements",
        ),
        pytest.param(
            "$x = new #[A] class\n    extends Task {};",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="anonymous-attribute-and-multiline-base",
        ),
        pytest.param(
            "$x = new #[A]\n    class\n    extends Task {};",
            ("counts", "unused", "unused"),
            [(6, "package:Demo\\Task", "inherit", "counts")],
            id="anonymous-inheritance-cites-class-keyword-not-attribute",
        ),
        pytest.param(
            "class X\n    extends Task {}",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "inherit", "counts")],
            id="inheritance-cites-declaration-line",
        ),
        pytest.param(
            "new\n    Task();",
            ("counts", "unused", "unused"),
            [(6, "package:Demo\\Task", "call", "counts")],
            id="constructor-cites-type-line",
        ),
        pytest.param(
            r"\Other\Task::run();",
            ("unused", "unused", "unused"),
            [],
            id="absolute-static-call",
        ),
        pytest.param(
            r"new \Other\Task();",
            ("unused", "unused", "unused"),
            [],
            id="absolute-constructor",
        ),
        pytest.param(
            r"\Other\Task();",
            ("unused", "unused", "unused"),
            [],
            id="absolute-function-call",
        ),
        pytest.param(
            r"namespace\Task::run();",
            ("unused", "unused", "unused"),
            [],
            id="relative-static-call",
        ),
        pytest.param(
            r"Sub\Task::run();",
            ("unused", "unused", "unused"),
            [],
            id="qualified-static-call",
        ),
        pytest.param(
            r"class X extends \Other\Task {}",
            ("unused", "unused", "unused"),
            [],
            id="absolute-base",
        ),
        pytest.param(
            r"class X extends Sub\Task {}",
            ("unused", "unused", "unused"),
            [],
            id="qualified-base",
        ),
        pytest.param(
            r"Task\Sub::run();",
            ("counts", "unused", "unused"),
            [(5, "package:Demo\\Task", "call", "counts")],
            id="namespace-alias-static-call-uses-class-table",
        ),
        pytest.param(
            "$o->Task();",
            ("unused", "unused", "unused"),
            [],
            id="member-call-name-is-not-an-import-use",
        ),
        pytest.param(
            "Foo::Task();",
            ("unused", "unused", "unused"),
            [],
            id="static-member-name-is-not-an-import-use",
        ),
        pytest.param(
            "$o?->Task();",
            ("unused", "unused", "unused"),
            [],
            id="nullsafe-member-call",
        ),
        pytest.param(
            "$o->Task;", ("unused", "unused", "unused"), [], id="property-access"
        ),
        pytest.param(
            "Foo::Task;", ("unused", "unused", "unused"), [], id="class-constant-access"
        ),
        pytest.param(
            "Foo::{Task};",
            ("unused", "unused", "counts"),
            [],
            id="dynamic-class-constant",
        ),
        pytest.param(
            "$o->{Task}();",
            ("unused", "unused", "counts"),
            [],
            id="dynamic-member-call",
        ),
        pytest.param(
            "Foo::{Task}();",
            ("unused", "unused", "counts"),
            [],
            id="dynamic-static-call",
        ),
        pytest.param(
            "f(Task: 1);", ("unused", "unused", "unused"), [], id="named-argument"
        ),
        pytest.param(
            "class X { function Task() {} }",
            ("unused", "unused", "unused"),
            [],
            id="method-declaration",
        ),
        pytest.param(
            "enum E { case Task; }", ("unused", "unused", "unused"), [], id="enum-case"
        ),
        pytest.param(
            "class X { use A { foo as Task; } }",
            ("unused", "unused", "unused"),
            [],
            id="trait-alias",
        ),
        pytest.param(
            "goto Task; Task:", ("unused", "unused", "unused"), [], id="goto-label"
        ),
        pytest.param(
            'echo "$o->Task";',
            ("counts", "counts", "counts"),
            [],
            id="interpolated-member",
        ),
        pytest.param(
            "$out = `echo $o->Task`;",
            ("counts", "counts", "counts"),
            [],
            id="backtick-interpolated-member",
        ),
        pytest.param(
            "echo Task;", ("unused", "unused", "counts"), [], id="bare-constant"
        ),
        pytest.param(
            "const VALUE = Task;",
            ("unused", "unused", "counts"),
            [],
            id="constant-in-initializer",
        ),
        pytest.param(
            "function f(Task $arg) {}", ("counts", "unused", "unused"), [], id="type"
        ),
        pytest.param(
            "try {} catch (Task $e) {}",
            ("counts", "unused", "unused"),
            [],
            id="catch-type",
        ),
        pytest.param(
            "$a instanceof Task;", ("counts", "unused", "unused"), [], id="instanceof"
        ),
        pytest.param(
            "#[Task] class X {}", ("counts", "unused", "unused"), [], id="attribute"
        ),
        pytest.param(
            "Task::class;", ("counts", "unused", "unused"), [], id="class-literal"
        ),
        pytest.param(
            "Task::C;", ("counts", "unused", "unused"), [], id="class-constant"
        ),
        pytest.param("// Task", ("counts", "counts", "counts"), [], id="comment"),
        pytest.param("echo 'Task';", ("counts", "counts", "counts"), [], id="string"),
    ],
)
async def test_php_usage_matches_only_the_right_name_kind(
    tmp_path: Path,
    code: str,
    statuses: tuple[ReferenceStatus, ReferenceStatus, ReferenceStatus],
    usage: list[tuple[int, str, ReferenceKind, ReferenceStatus]],
) -> None:
    (tmp_path / "a.php").write_text(
        "<?php\nuse Demo\\Task;\nuse function Lib\\invoke as Task;\n"
        "use const Lib\\VALUE as Task;\n" + code,
        encoding="utf-8",
    )

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert all(r.from_file == "a.php" and r.relation is None for r in scan.references)
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (2, "package:Demo\\Task", "import", statuses[0]),
        (3, "package:Lib\\invoke", "import", statuses[1]),
        (4, "package:Lib\\VALUE", "import", statuses[2]),
        *usage,
    ]
    assert scan.external_sites == {
        "Demo\\Task": [("a.php", 2)],
        "Lib\\invoke": [("a.php", 3)],
        "Lib\\VALUE": [("a.php", 4)],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status", "relation"),
    [
        pytest.param(r"new Q\Task();", "counts", "call", id="constructor"),
        pytest.param(r"new Q\R\Task();", "counts", "call", id="deeper-constructor"),
        pytest.param(r"Q\Task::run();", "counts", "call", id="static-call"),
        pytest.param(r"Q\f();", "counts", "call", id="function-call"),
        pytest.param(r"class X extends Q\Task {}", "counts", "inherit", id="extends"),
        pytest.param(
            r"class X implements Q\Task {}", "counts", "inherit", id="implements"
        ),
        pytest.param(
            r"new class extends Q\Task {};", "counts", "inherit", id="anonymous-extends"
        ),
        pytest.param(r"new \Q\Task();", "unused", None, id="absolute-name"),
        pytest.param(r"new namespace\Q\Task();", "unused", None, id="relative-name"),
        pytest.param(r"new Sub\Q();", "unused", None, id="alias-is-not-the-prefix"),
    ],
)
async def test_php_namespace_aliases_reference_external_package(
    tmp_path: Path, code: str, status: ReferenceStatus, relation: ReferenceKind | None
) -> None:
    (tmp_path / "a.php").write_text(f"<?php\nuse P\\Q;\n{code}", encoding="utf-8")
    expected: list[tuple[int, str, ReferenceKind, ReferenceStatus]] = [
        (2, "package:P\\Q", "import", status)
    ]
    if relation is not None:
        expected.append((3, "package:P\\Q", relation, "counts"))

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == expected
    assert scan.external_sites == {"P\\Q": [("a.php", 2)]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            "namespace A {\nuse P\\Q\\T;\nT::a();\nclass C extends T {}\n}\n"
            "namespace B { use R\\S\\T; }",
            id="braced",
        ),
        pytest.param(
            "namespace A;\nuse P\\Q\\T;\nT::a();\nclass C extends T {}\n\n"
            "namespace B; use R\\S\\T;",
            id="unbraced",
        ),
    ],
)
async def test_php_aliases_are_local_to_each_namespace_block(
    tmp_path: Path, body: str
) -> None:
    (tmp_path / "a.php").write_text("<?php\n" + body, encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert all(r.from_file == "a.php" and r.relation is None for r in scan.references)
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (3, "package:P\\Q", "import", "counts"),
        (4, "package:P\\Q", "call", "counts"),
        (5, "package:P\\Q", "inherit", "counts"),
        (7, "package:R\\S", "import", "unused"),
    ]
    assert scan.external_sites == {"P\\Q": [("a.php", 3)], "R\\S": [("a.php", 7)]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mention",
    [
        pytest.param("/* namespace Task */", id="comment"),
        pytest.param("echo 'namespace Task';", id="string"),
    ],
)
async def test_php_namespace_header_does_not_mask_earlier_text(
    tmp_path: Path, mention: str
) -> None:
    (tmp_path / "a.php").write_text(
        f"<?php namespace A {{ use Vendor\\Task; {mention} }} namespace Task {{}}",
        encoding="utf-8",
    )

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert [(r.from_file, r.line, r.to, r.kind, r.status) for r in scan.references] == [
        ("a.php", 1, "package:Vendor\\Task", "import", "counts"),
    ]
    assert scan.external_sites == {"Vendor\\Task": [("a.php", 1)]}


@pytest.mark.asyncio
async def test_mixed_language_external_evidence_keeps_scan_order(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.php").write_text(
        "<?php use shared_dep; use first_php_dep;\nshared_dep::run();",
        encoding="utf-8",
    )
    (tmp_path / "b.py").write_text(
        "import only_python_dep\nimport shared_dep\nshared_dep.run()\n",
        encoding="utf-8",
    )
    (tmp_path / "c.php").write_text("<?php use shared_dep;", encoding="utf-8")

    scan = await scan_references(
        project_root=tmp_path, files=["c.php", "b.py", "a.php"]
    )

    assert [(r.from_file, r.line, r.to, r.kind, r.status) for r in scan.references] == [
        ("a.php", 1, "package:first_php_dep", "import", "unused"),
        ("a.php", 1, "package:shared_dep", "import", "counts"),
        ("a.php", 2, "package:shared_dep", "call", "counts"),
        ("b.py", 1, "package:only_python_dep", "import", "unused"),
        ("b.py", 2, "package:shared_dep", "import", "counts"),
        ("b.py", 3, "package:shared_dep", "call", "counts"),
        ("c.php", 1, "package:shared_dep", "import", "unused"),
    ]
    assert list(scan.external_sites.items()) == [
        ("shared_dep", [("a.php", 1), ("b.py", 2), ("c.php", 1)]),
        ("first_php_dep", [("a.php", 1)]),
        ("only_python_dep", [("b.py", 1)]),
    ]


@pytest.mark.asyncio
async def test_php_single_namespace_counts_preamble_text(tmp_path: Path) -> None:
    (tmp_path / "a.php").write_text(
        "<?php\n/** café mentions Task. */\nnamespace A;\nuse Demo\\Task;",
        encoding="utf-8",
    )

    scan = await scan_references(project_root=tmp_path, files=["a.php"])

    assert all(r.from_file == "a.php" and r.relation is None for r in scan.references)
    assert [(r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (4, "package:Demo\\Task", "import", "counts"),
    ]
    assert scan.external_sites == {"Demo\\Task": [("a.php", 4)]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "suffix", ["module", "install", "inc", "theme", "profile", "engine", "INC"]
)
async def test_drupal_php_references_match_php_file(
    tmp_path: Path, suffix: str
) -> None:
    source = (
        "<?php\nuse Vendor\\Client\\Gateway as Remote;\n"
        "require('./Base.php');\n"
        "class Client extends Remote {}\nnew Remote();\n"
    )
    files = ["client.php", f"client.{suffix}"]
    for name in files:
        (tmp_path / name).write_text(source, encoding="utf-8")
    (tmp_path / "Base.php").write_text("<?php\nclass Base {}\n", encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=files)

    expected = [
        (2, "package:Vendor\\Client", "import", "counts"),
        (3, "Base.php", "import", "counts"),
        (4, "package:Vendor\\Client", "inherit", "counts"),
        (5, "package:Vendor\\Client", "call", "counts"),
    ]
    assert [(r.from_file, r.line, r.to, r.kind, r.status) for r in scan.references] == [
        (name, *row) for name in sorted(files) for row in expected
    ]


@pytest.mark.asyncio
async def test_reference_scan_ignores_assembler_inc(tmp_path: Path) -> None:
    (tmp_path / "registers.inc").write_text("BITS 64\nmov eax, 1\n", encoding="utf-8")

    scan = await scan_references(project_root=tmp_path, files=["registers.inc"])

    assert scan.references == []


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
