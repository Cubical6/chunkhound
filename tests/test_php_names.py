"""PHP name extraction contracts for parsed files and standalone imports."""

import pytest
import tree_sitter
import tree_sitter_php

from chunkhound.parsers.mappings.php_names import (
    ImportKind,
    PhpDeclaration,
    PhpImport,
    class_name_key,
    imports_from_statement,
    names_from_tree,
)


def parse_php(source: str) -> tree_sitter.Node:
    """Prepare a syntax tree from a PHP source file."""
    parser = tree_sitter.Parser(tree_sitter.Language(tree_sitter_php.language_php()))
    return parser.parse(source.encode("utf-8")).root_node


def test_plain_namespaces_keep_aliases_in_separate_blocks() -> None:
    root = parse_php(
        "<?php\n"
        "class Before {}\n"
        "use A\\Before as Same;\n"
        "namespace App\\Data;\n"
        "use A\\First as Same;\n"
        "#[Marker] final class First {}\n"
        "class Second {}\n"
        "interface Reader {}\n"
        "trait Shared {}\n"
        "enum Mode {}\n"
        "// class Comment {}\n"
        "$text = 'class Text {}';\n"
        "$object = new class {};\n"
        "namespace App\\Data;\n"
        "use B\\Second as Same;\n"
        "class Last {}\n"
    )

    declarations, imports = names_from_tree(root)

    assert declarations == [
        PhpDeclaration("class", "Before", 2),
        PhpDeclaration("class", "App\\Data\\First", 6),
        PhpDeclaration("class", "App\\Data\\Second", 7),
        PhpDeclaration("interface", "App\\Data\\Reader", 8),
        PhpDeclaration("trait", "App\\Data\\Shared", 9),
        PhpDeclaration("enum", "App\\Data\\Mode", 10),
        PhpDeclaration("class", "App\\Data\\Last", 16),
    ]
    assert imports == [
        PhpImport("A\\Before", "Same", "class", 3, 0),
        PhpImport("A\\First", "Same", "class", 5, 1),
        PhpImport("B\\Second", "Same", "class", 15, 2),
    ]


def test_braced_namespaces_scope_conditional_classes_and_imports() -> None:
    root = parse_php(
        "<?php\n"
        "namespace App {\n"
        "  use A\\{One as Local, Two};\n"
        "  if ($a) { class One {} }\n"
        "  elseif ($b) { class Two {} }\n"
        "  else { class Three {} }\n"
        "  if ($a): class Four {};\n"
        "  elseif ($b): class Five {};\n"
        "  else: class Six {};\n"
        "  endif;\n"
        "}\n"
        "namespace {\n"
        "  use B\\One as Local;\n"
        "  class GlobalType {}\n"
        "}\n"
    )

    declarations, imports = names_from_tree(root)

    assert declarations == [
        PhpDeclaration("class", "App\\One", 4),
        PhpDeclaration("class", "App\\Two", 5),
        PhpDeclaration("class", "App\\Three", 6),
        PhpDeclaration("class", "App\\Four", 7),
        PhpDeclaration("class", "App\\Five", 8),
        PhpDeclaration("class", "App\\Six", 9),
        PhpDeclaration("class", "GlobalType", 14),
    ]
    assert imports == [
        PhpImport("A\\One", "Local", "class", 3, 1),
        PhpImport("A\\Two", "Two", "class", 3, 1),
        PhpImport("B\\One", "Local", "class", 13, 2),
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (r"use A\{B as C, D\E};", [(r"A\B", "C", "class"), (r"A\D\E", "E", "class")]),
        (r"use A\B, A\D;", [(r"A\B", "B", "class"), (r"A\D", "D", "class")]),
        (r"use A\{B, C,};", [(r"A\B", "B", "class"), (r"A\C", "C", "class")]),
        pytest.param(
            r"use \A\{B, C};",
            [(r"A\B", "B", "class"), (r"A\C", "C", "class")],
            id="leading-backslash-group",
        ),
        (
            r"use A\{function f, const K, G};",
            [(r"A\f", "f", "function"), (r"A\K", "K", "const"), (r"A\G", "G", "class")],
        ),
        (
            r"use function A\{f, g};",
            [(r"A\f", "f", "function"), (r"A\g", "g", "function")],
        ),
        pytest.param(
            r"use function A\f, A\g;",
            [(r"A\f", "f", "function"), (r"A\g", "g", "function")],
            id="function-kind-across-comma-list",
        ),
        (
            r"USE A\{B AS C, FUNCTION f};",
            [(r"A\B", "C", "class"), (r"A\f", "f", "function")],
        ),
        (
            r"use A\{Function\X, List};",
            [(r"A\Function\X", "X", "class"), (r"A\List", "List", "class")],
        ),
        (r"use Legacy_Task;", [("Legacy_Task", "Legacy_Task", "class")]),
        pytest.param(r"use A\{B}", [(r"A\B", "B", "class")], id="implicit-group-end"),
        pytest.param(
            r"use A\B // c", [(r"A\B", "B", "class")], id="implicit-end-line-comment"
        ),
        pytest.param(
            r"use A\{B, C} /* c */",
            [(r"A\B", "B", "class"), (r"A\C", "C", "class")],
            id="implicit-group-end-block-comment",
        ),
        pytest.param(
            "use A\\{ // c, d;\n B,\n # {x}\n C };",
            [(r"A\B", "B", "class"), (r"A\C", "C", "class")],
            id="comments-in-group",
        ),
    ],
)
def test_use_yields_individual_names_aliases_and_kinds(
    text: str, expected: list[tuple[str, str, ImportKind]]
) -> None:
    imports = imports_from_statement(text)

    assert imports == [
        PhpImport(name, alias, kind, 1, 0) for name, alias, kind in expected
    ]


@pytest.mark.parametrize(
    "text",
    [
        r"use A\{B C};",
        r"use A\{};",
        r"use A\{B}; use C\D;",
        r"use A\{B;",
        r"use A\{B C}",
        r"use A\{}",
        r"use A\B as",
        r"use A\B as ;",
    ],
)
def test_invalid_or_incomplete_statement_has_no_imports(text: str) -> None:
    assert imports_from_statement(text) == []


def test_declarations_include_functions_and_expressions_in_source_order() -> None:
    root = parse_php(
        "<?php\n"
        "namespace App;\n"
        "function boot() { class InFunction {} }\n"
        "{ class InBlock {} }\n"
        "class Container {}\n"
        "$boot = function () { class InExpression {} };\n"
        "if ($a) { if ($b) { class InNestedIf {} } }\n"
        "f(function () { interface Contract {} trait Shared {} enum Mode {} });\n"
    )

    declarations, _ = names_from_tree(root)

    assert declarations == [
        PhpDeclaration("class", "App\\InFunction", 3),
        PhpDeclaration("class", "App\\InBlock", 4),
        PhpDeclaration("class", "App\\Container", 5),
        PhpDeclaration("class", "App\\InExpression", 6),
        PhpDeclaration("class", "App\\InNestedIf", 7),
        PhpDeclaration("interface", "App\\Contract", 8),
        PhpDeclaration("trait", "App\\Shared", 8),
        PhpDeclaration("enum", "App\\Mode", 8),
    ]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param("try { class Task {} } finally {}", ["App\\Task"], id="try"),
        pytest.param(
            "try {} catch (Exception $e) { class Task {} }", ["App\\Task"], id="catch"
        ),
        pytest.param("try {} finally { class Task {} }", ["App\\Task"], id="finally"),
        pytest.param("while ($x): class Task {} endwhile;", ["App\\Task"], id="while"),
        pytest.param("do { class Task {} } while ($x);", ["App\\Task"], id="do"),
        pytest.param("for (;;): class Task {} endfor;", ["App\\Task"], id="for"),
        pytest.param(
            "foreach ($xs as $x) { class Task {} }", ["App\\Task"], id="foreach"
        ),
        pytest.param(
            "switch ($x): case 1: class Task {} endswitch;",
            ["App\\Task"],
            id="switch-case",
        ),
        pytest.param(
            "switch ($x) { default: class Task {} }", ["App\\Task"], id="switch-default"
        ),
        pytest.param("declare(ticks=1) { class Task {} }", ["App\\Task"], id="declare"),
        pytest.param(
            "declare(ticks=1): class Task {} enddeclare;",
            ["App\\Task"],
            id="declare-colon",
        ),
        pytest.param(
            "function boot() { try { class Task {} } finally {} }",
            ["App\\Task"],
            id="function-body",
        ),
    ],
)
def test_declarations_are_found_in_nested_blocks(
    body: str, expected: list[str]
) -> None:
    root = parse_php("<?php\nnamespace App;\n" + body)

    declarations, imports = names_from_tree(root)

    assert not root.has_error
    assert declarations == [PhpDeclaration("class", name, 3) for name in expected]
    assert imports == []


def test_compiler_halt_keeps_only_earlier_declarations_and_imports() -> None:
    root = parse_php(
        "<?php\n"
        "namespace P;\n"
        "use A\\ImportedBefore;\n"
        "class Before {}\n"
        "__halt_compiler(/* data follows */);\n"
        "namespace Q;\n"
        "use A\\ImportedAfter;\n"
        "class After {}\n"
    )

    declarations, imports = names_from_tree(root)

    assert declarations == [PhpDeclaration("class", "P\\Before", 4)]
    assert imports == [PhpImport("A\\ImportedBefore", "ImportedBefore", "class", 3, 1)]


def test_recovery_node_does_not_contribute_declarations() -> None:
    root = parse_php("<?php $x = [function () { class Recovered {} }")

    declarations, _ = names_from_tree(root)

    assert root.has_error
    assert declarations == []


def test_recovered_use_without_a_real_terminator_has_no_imports() -> None:
    root = parse_php("<?php use P\\{A\nclass X {}")

    _, imports = names_from_tree(root)

    assert root.has_error
    assert imports == []


def test_deeply_nested_declaration_is_found_without_recursion() -> None:
    root = parse_php("<?php\n" + "if ($x) {" * 1100 + "class Nested {}" + "}" * 1100)

    declarations, _ = names_from_tree(root)

    assert declarations == [PhpDeclaration("class", "Nested", 2)]


def test_class_name_comparison_folds_only_ascii() -> None:
    assert class_name_key(r"App\TASK") == class_name_key(r"App\Task")
    assert class_name_key(r"App\É") != class_name_key(r"App\é")
