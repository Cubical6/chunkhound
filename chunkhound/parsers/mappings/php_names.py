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
    tokens: list[tree_sitter.Node], line: int, block: int
) -> list[PhpImport]:
    """Resolve shared prefixes and qualifiers while rejecting malformed lists."""
    if len(tokens) < 3 or tokens[0].type != "use" or tokens[-1].type != ";":
        return []
    tokens = tokens[1:-1]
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


def _block_names(
    node: tree_sitter.Node,
    namespace: str,
    block: int,
    declarations: list[PhpDeclaration],
    imports: list[PhpImport],
) -> None:
    """Append names found within a single namespace scope."""
    stack = [node]
    while stack:
        current = stack.pop()
        node_type = current.type
        kind = _DECLARATIONS.get(node_type)
        if kind is not None:
            name = current.child_by_field_name("name")
            if name is not None and (local_name := _identifier(name)):
                full_name = f"{namespace}\\{local_name}" if namespace else local_name
                declarations.append(
                    PhpDeclaration(kind, full_name, current.start_point.row + 1)
                )
        elif node_type == "namespace_use_declaration":
            imports.extend(
                _import_list(_leaves(current), current.start_point.row + 1, block)
            )
        elif node_type in _STATEMENT_BLOCKS:
            # Stay in statement scope to exclude function and expression internals.
            stack.extend(reversed(current.named_children))


def names_from_tree(
    root: tree_sitter.Node,
) -> tuple[list[PhpDeclaration], list[PhpImport]]:
    """Return declared types and individual imports in source order."""
    declarations: list[PhpDeclaration] = []
    imports: list[PhpImport] = []
    block = 0
    namespace = ""
    for node in root.named_children:
        if node.type != "namespace_definition":
            _block_names(node, namespace, block, declarations, imports)
            continue
        block += 1
        name = node.child_by_field_name("name")
        namespace = _qualified_name(_leaves(name)) if name is not None else ""
        body = node.child_by_field_name("body")
        if body is not None:
            _block_names(body, namespace, block, declarations, imports)
            namespace = ""
    return declarations, imports


def declarations_from_source(source: bytes) -> list[PhpDeclaration]:
    """Read the declared types from current PHP source."""
    root = tree_sitter.Parser(_PHP).parse(source).root_node
    declarations, _ = names_from_tree(root)
    return declarations


def _parse_use_statement(text: str) -> tree_sitter.Node | None:
    """Find an import node only when it is the entire statement supplied."""
    try:
        source = ("<?php " + text).encode("utf-8")
    except UnicodeEncodeError:
        return None
    # A parser belongs to one call so concurrent callers never share mutable state.
    parser = tree_sitter.Parser(_PHP)
    root = parser.parse(source).root_node
    nodes = [node for node in root.children if node.type != "comment"]
    if [node.type for node in nodes] != ["php_tag", "namespace_use_declaration"]:
        return None
    return nodes[1]


def imports_from_statement(text: str) -> list[PhpImport]:
    """Return the individual imports in a complete standalone statement."""
    node = _parse_use_statement(text)
    if node is None:
        return []
    return _import_list(_leaves(node), node.start_point.row + 1, 0)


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
    parts = []
    for item in _import_list(tokens, node.start_point.row + 1, 0):
        qualifier = f"{item.kind} " if item.kind != "class" else ""
        local_name = item.full_name.rsplit("\\", 1)[-1]
        alias = f" as {item.alias}" if item.alias != local_name else ""
        parts.append(f"use {qualifier}{item.full_name}{alias};")
    return parts
