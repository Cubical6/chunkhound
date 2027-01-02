"""Read declared and imported names from PHP syntax trees."""

from dataclasses import dataclass
from typing import Literal

import tree_sitter
import tree_sitter_php

DeclarationKind = Literal["class", "interface", "trait", "enum"]
ImportKind = Literal["class", "function", "const"]

_PHP = tree_sitter.Language(tree_sitter_php.language_php())
_DECLARATIONS: dict[str, DeclarationKind] = {
    "class_declaration": "class",
    "interface_declaration": "interface",
    "trait_declaration": "trait",
    "enum_declaration": "enum",
}
_NAME_QUERY = tree_sitter.Query(
    _PHP,
    "[(class_declaration) (interface_declaration) (trait_declaration) "
    "(enum_declaration) (namespace_use_declaration)] @name",
)
_STATEMENT_BLOCKS = frozenset(
    {
        "program",
        "compound_statement",
        "if_statement",
        "else_clause",
        "else_if_clause",
        "colon_block",
        "try_statement",
        "catch_clause",
        "finally_clause",
        "while_statement",
        "do_statement",
        "for_statement",
        "foreach_statement",
        "switch_statement",
        "switch_block",
        "case_statement",
        "default_statement",
        "declare_statement",
    }
)
_ASCII_FOLD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class PhpDeclaration:
    """Describe a named type and its source line."""

    kind: DeclarationKind
    full_name: str
    line: int


@dataclass(frozen=True)
class PhpImport:
    """Describe an imported name and the scope where its alias is bound."""

    full_name: str
    alias: str
    kind: ImportKind
    line: int
    namespace_block: int

    def canonical_statement(self) -> str:
        """Render a single binding for text-based import resolvers."""
        qualifier = f"{self.kind} " if self.kind != "class" else ""
        local_name = self.full_name.rsplit("\\", 1)[-1]
        alias = f" as {self.alias}" if self.alias != local_name else ""
        return f"use {qualifier}{self.full_name}{alias};"


def class_name_key(name: str) -> str:
    """Return the case-insensitive comparison key for a qualified type name."""
    return name.lstrip("\\").translate(_ASCII_FOLD)


def _text(node: tree_sitter.Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _leaves(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    """Collect concrete syntax tokens in source order."""
    # Valid PHP can lose clause and group boundaries during error recovery,
    # but the concrete tokens still preserve them.
    leaves = []
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "comment" or current.is_missing:
            continue
        if current.child_count:
            stack.extend(reversed(current.children))
        else:
            leaves.append(current)
    return leaves


def _identifier(token: tree_sitter.Node) -> str:
    text = _text(token)
    if not text or text[0] in "0123456789":
        return ""
    if not all(c == "_" or c.isalnum() or not c.isascii() for c in text):
        return ""
    return text


def _qualified_name(tokens: list[tree_sitter.Node], *, absolute: bool = True) -> str:
    """Return a normalized name only if the entire token sequence forms one."""
    if absolute and tokens and tokens[0].type == "\\":
        tokens = tokens[1:]
    if len(tokens) % 2 == 0 or any(token.type != "\\" for token in tokens[1::2]):
        return ""
    parts = [_identifier(token) for token in tokens[::2]]
    return "\\".join(parts) if all(parts) else ""


def _import_kind(tokens: list[tree_sitter.Node]) -> ImportKind:
    """Distinguish a kind qualifier from a keyword used as a name segment."""
    if len(tokens) < 2:
        return "class"
    first, following = tokens[:2]
    if following.type == "\\" and first.end_byte == following.start_byte:
        return "class"
    if first.type == "function":
        return "function"
    if first.type == "const":
        return "const"
    return "class"


def _import_name(
    tokens: list[tree_sitter.Node], *, absolute: bool
) -> tuple[str, str] | None:
    if len(tokens) >= 3 and tokens[-2].type == "as":
        name = _qualified_name(tokens[:-2], absolute=absolute)
        alias = _identifier(tokens[-1])
    else:
        name = _qualified_name(tokens, absolute=absolute)
        alias = name.rsplit("\\", 1)[-1]
    return (name, alias) if name and alias else None


def _import_list(
    tokens: list[tree_sitter.Node], node: tree_sitter.Node, block: int
) -> list[PhpImport]:
    """Resolve shared prefixes and qualifiers while rejecting malformed lists."""
    if len(tokens) < 2 or tokens[0].type != "use":
        return []
    if tokens[-1].type == ";":
        tokens = tokens[1:-1]
    elif node.has_error:
        return []
    else:
        tokens = tokens[1:]
    line = node.start_point.row + 1
    default_kind = _import_kind(tokens)
    if default_kind != "class":
        tokens = tokens[1:]

    opening = next((i for i, token in enumerate(tokens) if token.type == "{"), None)
    prefix = ""
    if opening is not None:
        if opening < 2 or tokens[opening - 1].type != "\\" or tokens[-1].type != "}":
            return []
        prefix = _qualified_name(tokens[: opening - 1])
        if not prefix:
            return []
        tokens = tokens[opening + 1 : -1]
        if tokens and tokens[-1].type == ",":
            tokens = tokens[:-1]
        prefix += "\\"

    imports = []
    start = 0
    boundaries = [i for i, token in enumerate(tokens) if token.type == ","]
    for end in (*boundaries, len(tokens)):
        clause = tokens[start:end]
        start = end + 1
        kind = default_kind
        if opening is not None and kind == "class":
            kind = _import_kind(clause)
            if kind != "class":
                clause = clause[1:]
        name = _import_name(clause, absolute=opening is None)
        if name is None:
            return []
        full_name, alias = name
        imports.append(PhpImport(prefix + full_name, alias, kind, line, block))
    return imports


def _in_import_scope(node: tree_sitter.Node, root: tree_sitter.Node) -> bool:
    """Keep imports in file and namespace statement blocks, not function bodies."""
    while (parent := node.parent) is not None:
        if parent == root:
            return True
        if parent.type == "namespace_definition":
            return parent.parent == root and parent.child_by_field_name("body") == node
        if parent.type not in _STATEMENT_BLOCKS:
            return False
        node = parent
    return False


def _inside_error(node: tree_sitter.Node) -> bool:
    """Check whether recovery syntax encloses a declaration."""
    while (parent := node.parent) is not None:
        if parent.is_error:
            return True
        node = parent
    return False


def _is_compiler_halt(statement: tree_sitter.Node) -> bool:
    """Recognize the standalone directive that starts uninterpreted data."""
    expression = statement.named_child(0)
    if expression is None or expression.type != "function_call_expression":
        return False
    name = expression.child_by_field_name("function")
    if (
        name is None
        or name.type != "name"
        or (name.text or b"").lower() != b"__halt_compiler"
    ):
        return False
    arguments = expression.child_by_field_name("arguments")
    return (
        not statement.has_error
        and arguments is not None
        and all(child.type == "comment" for child in arguments.named_children)
    )


def names_from_tree(
    root: tree_sitter.Node,
) -> tuple[list[PhpDeclaration], list[PhpImport]]:
    """Return declared types and individual imports in source order."""
    declarations: list[PhpDeclaration] = []
    imports: list[PhpImport] = []
    nodes = tree_sitter.QueryCursor(_NAME_QUERY).captures(root).get("name", [])
    code_end = root.end_byte
    for node in root.named_children:
        node_type = node.type
        if node_type == "namespace_definition":
            nodes.append(node)
        elif node_type == "expression_statement" and _is_compiler_halt(node):
            code_end = node.end_byte
            break
    damaged = root.has_error
    block = 0
    namespace = ""
    scope_end = root.end_byte
    for node in sorted(nodes, key=lambda node: node.start_byte):
        if node.start_byte >= code_end:
            break
        if node.type == "namespace_definition":
            block += 1
            name = node.child_by_field_name("name")
            namespace = _qualified_name(_leaves(name)) if name is not None else ""
            body = node.child_by_field_name("body")
            scope_end = body.end_byte if body is not None else root.end_byte
            continue
        if node.start_byte >= scope_end:
            namespace = ""
        if node.type == "namespace_use_declaration":
            if _in_import_scope(node, root):
                imports.extend(_import_list(_leaves(node), node, block))
            continue
        if damaged and _inside_error(node):
            continue
        name = node.child_by_field_name("name")
        if name is not None and (local_name := _identifier(name)):
            full_name = f"{namespace}\\{local_name}" if namespace else local_name
            declarations.append(
                PhpDeclaration(
                    _DECLARATIONS[node.type], full_name, node.start_point.row + 1
                )
            )
    return declarations, imports


def declarations_from_source(source: bytes) -> list[PhpDeclaration]:
    """Read the declared types from current PHP source."""
    root = tree_sitter.Parser(_PHP).parse(source).root_node
    declarations, _ = names_from_tree(root)
    return declarations


def namespaces_from_source(source: bytes) -> set[str]:
    """Read complete, undamaged namespace headers with original casing.

    An explicit global namespace is represented by an empty name.
    """
    root = tree_sitter.Parser(_PHP).parse(source).root_node
    namespaces: set[str] = set()
    for node in root.named_children:
        if node.type != "namespace_definition" or node.has_error:
            continue
        name = node.child_by_field_name("name")
        if name is None:
            namespaces.add("")
        elif normalized := _qualified_name(_leaves(name)):
            namespaces.add(normalized)
    return namespaces


def _parse_use_statement(text: str) -> tree_sitter.Node | None:
    """Find an import node only when it is the entire statement supplied."""
    # The closing tag can terminate the statement without being part of its node.
    try:
        source = ("<?php " + text + " ?>").encode("utf-8")
    except UnicodeEncodeError:
        return None
    # A parser belongs to one call so concurrent callers never share mutable state.
    parser = tree_sitter.Parser(_PHP)
    root = parser.parse(source).root_node
    nodes = [node for node in root.children if node.type != "comment"]
    if [node.type for node in nodes] != [
        "php_tag",
        "namespace_use_declaration",
        "text_interpolation",
    ]:
        return None
    return nodes[1]


def imports_from_statement(text: str) -> list[PhpImport]:
    """Return the individual imports in a complete standalone statement."""
    node = _parse_use_statement(text)
    if node is None:
        return []
    return _import_list(_leaves(node), node, 0)


def split_use_statement(text: str) -> list[str] | None:
    """Return canonical import parts, or no result if splitting does not apply."""
    if "{" not in text and "," not in text:
        return None
    node = _parse_use_statement(text)
    if node is None:
        return None
    tokens = _leaves(node)
    if not any(token.type in {"{", ","} for token in tokens):
        return None
    return [item.canonical_statement() for item in _import_list(tokens, node, 0)]
