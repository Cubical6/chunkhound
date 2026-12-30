"""Collect syntax-aware PHP import usage without retaining the source tree."""

from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from tree_sitter import Node

from chunkhound.parsers.mappings.php_names import ImportKind

_NAME_NODES = {"name", "qualified_name", "relative_name"}
_IMPORT_KINDS: tuple[ImportKind, ...] = ("class", "function", "const")
_STRING_NODES = {
    "string",
    "encapsed_string",
    "heredoc",
    "nowdoc",
    "shell_command_expression",
}
_BASE_CLAUSES = {"base_clause", "class_interface_clause"}
_CLASS_LISTS = _BASE_CLAUSES | {
    "named_type",
    "use_declaration",
    "use_instead_of_clause",
}
_FIRST_CLASS_NAME = {
    "object_creation_expression",
    "class_constant_access_expression",
    "attribute",
}
_OTHER_NAMES = {
    "variable_name",
    "dynamic_variable_name",
    "goto_statement",
    "named_label_statement",
    "namespace_name",
    "namespace_definition",
    "use_as_clause",
}


@dataclass(frozen=True)
class PhpStatement:
    """Locate a complete import statement in the source text."""

    start: int
    end: int
    line: int


@dataclass(frozen=True)
class PhpUse:
    """Describe a direct call or base type named through an import alias."""

    alias: str
    kind: ImportKind
    relation: Literal["call", "inherit"]
    line: int
    start: int
    qualified: bool


@dataclass(frozen=True)
class PhpBlock:
    """Keep the import and usage evidence within one namespace scope."""

    start: int
    end: int
    statements: list[PhpStatement]
    uses: list[PhpUse]
    exclusions: dict[ImportKind, list[tuple[int, int]]]

    def status_body(self, masked: str, kind: ImportKind) -> str:
        """Limit text evidence to this scope and remove proven name mismatches."""
        return mask_ranges(
            masked[self.start : self.end],
            (
                (start - self.start, end - self.start)
                for start, end in self.exclusions[kind]
            ),
        )


def mask_ranges(content: str, ranges: Iterable[tuple[int, int]]) -> str:
    """Blank spans without moving any source offsets."""
    pieces: list[str] = []
    cursor = 0
    for start, end in sorted(ranges):
        if cursor < end:
            start = max(start, cursor)
            pieces.extend((content[cursor:start], " " * (end - start)))
            cursor = end
    pieces.append(content[cursor:])
    return "".join(pieces)


def _character_offsets(content: str) -> Callable[[int], int]:
    """Translate byte positions at character boundaries to text offsets."""
    positions = []
    extra_bytes = [0]
    if not content.isascii():
        for index, character in enumerate(content):
            if not character.isascii():
                extra_bytes.append(extra_bytes[-1] + len(character.encode("utf-8")) - 1)
                positions.append(index + 1 + extra_bytes[-1])

    def offset(byte: int) -> int:
        return byte - extra_bytes[bisect_right(positions, byte)]

    return offset


def _namespace_scopes(root: Node) -> Iterator[tuple[int, int, list[Node]]]:
    """Keep braced and semicolon namespaces distinct when there is more than one."""
    nodes = root.named_children
    namespaces = [
        i for i, node in enumerate(nodes) if node.type == "namespace_definition"
    ]
    if len(namespaces) <= 1:
        yield 0, root.end_byte, nodes
        return

    start = 0
    for index, following in zip(namespaces, [*namespaces[1:], len(nodes)], strict=True):
        namespace = nodes[index]
        if start < index:
            yield nodes[start].start_byte, namespace.start_byte, nodes[start:index]
        body = namespace.child_by_field_name("body")
        if body is not None:
            yield namespace.start_byte, namespace.end_byte, [namespace]
            start = index + 1
        else:
            end = (
                nodes[following].start_byte if following < len(nodes) else root.end_byte
            )
            yield namespace.start_byte, end, nodes[index:following]
            start = following
    if start < len(nodes):
        yield nodes[start].start_byte, root.end_byte, nodes[start:]


def _first_name(node: Node, parent: Node) -> bool:
    """Check whether a name leads its enclosing syntax, ignoring comments."""
    return (
        next(
            (child for child in parent.named_children if child.type != "comment"), None
        )
        == node
    )


def _braced_name_kind(node: Node) -> ImportKind | None:
    """Recognize a constant evaluated to compute a dynamic name."""
    previous = node.prev_sibling
    while previous is not None and previous.type == "comment":
        previous = previous.prev_sibling
    return "const" if previous is not None and previous.type == "{" else None


def _name_kind(node: Node, parent: Node) -> ImportKind | None:
    """Distinguish expression names from declarations, member names, and labels."""
    role = parent.type
    if (
        role == "function_call_expression"
        and parent.child_by_field_name("function") == node
    ):
        return "function"
    if role in _CLASS_LISTS:
        return "class"
    if role in _FIRST_CLASS_NAME:
        return "class" if _first_name(node, parent) else _braced_name_kind(node)
    if role in {"scoped_call_expression", "scoped_property_access_expression"}:
        if parent.child_by_field_name("scope") == node:
            return "class"
        return _braced_name_kind(node)
    if role == "binary_expression" and parent.child_by_field_name("right") == node:
        operator = parent.child_by_field_name("operator")
        if operator is not None and operator.type == "instanceof":
            return "class"
    if role in _OTHER_NAMES:
        return _braced_name_kind(node) if role == "dynamic_variable_name" else None
    if parent.child_by_field_name("name") == node:
        return _braced_name_kind(node)
    if role == "const_element" and _first_name(node, parent):
        return None
    return "const"


def _direct_usage(
    node: Node,
    parent: Node,
    kind: ImportKind | None,
    offset: Callable[[int], int],
    *,
    prefix: Node | None = None,
) -> PhpUse | None:
    """Cite direct imported calls and inheritance at the existing source lines."""
    if kind is None or kind == "const":
        return None
    relation: Literal["call", "inherit"] = "call"
    anchor: Node | None
    if kind == "function" or parent.type == "object_creation_expression":
        anchor = node
    elif parent.type == "scoped_call_expression":
        anchor = parent.child_by_field_name("name") or node
    elif parent.type in _BASE_CLAUSES:
        declaration = parent.parent
        if declaration is None:
            return None
        anchor = declaration.child_by_field_name("name")
        if declaration.type == "anonymous_class":
            anchor = next(
                (child for child in declaration.children if child.type == "class"), None
            )
        if anchor is None:
            return None
        relation = "inherit"
    else:
        return None
    return PhpUse(
        ((prefix or node).text or b"").decode(),
        "class" if prefix is not None else kind,
        relation,
        anchor.start_point.row + 1,
        offset(node.start_byte),
        qualified=prefix is not None,
    )


def _qualified_parts(node: Node) -> Iterator[Node]:
    """Visit the components of a qualified name but not its internal comments."""
    for child in node.named_children:
        if child.type == "name":
            yield child
        elif child.type == "namespace_name":
            yield from (part for part in child.named_children if part.type == "name")


def _collect_name(
    node: Node,
    in_string: bool,
    offset: Callable[[int], int],
    uses: list[PhpUse],
    exclusions: dict[ImportKind, list[tuple[int, int]]],
) -> None:
    """Collect direct relations and the spans disqualified as text evidence."""
    parent = node.parent
    if parent is None:
        return
    parts: list[tuple[Node, ImportKind | None]]
    if node.type == "name":
        kind = _name_kind(node, parent)
        if (use := _direct_usage(node, parent, kind, offset)) is not None:
            uses.append(use)
        parts = [(node, kind)]
    else:
        absolute = node.type == "relative_name" or (node.text or b"").startswith(b"\\")
        parts = [
            (part, "class" if index == 0 and not absolute else None)
            for index, part in enumerate(_qualified_parts(node))
        ]
        if not absolute and parts:
            use = _direct_usage(
                node, parent, _name_kind(node, parent), offset, prefix=parts[0][0]
            )
            if use is not None:
                uses.append(use)
    if not in_string:
        for part, allowed in parts:
            span = (offset(part.start_byte), offset(part.end_byte))
            for import_kind in _IMPORT_KINDS:
                if import_kind != allowed:
                    exclusions[import_kind].append(span)


def _collect_block(
    start: int, end: int, nodes: list[Node], offset: Callable[[int], int]
) -> PhpBlock:
    """Collect import spans and usages belonging to a single scope."""
    statements = []
    uses: list[PhpUse] = []
    exclusions: dict[ImportKind, list[tuple[int, int]]] = {
        kind: [] for kind in _IMPORT_KINDS
    }
    stack = [(node, False) for node in reversed(nodes)]
    while stack:
        node, in_string = stack.pop()
        if node.type == "namespace_use_declaration":
            statements.append(
                PhpStatement(
                    offset(node.start_byte),
                    offset(node.end_byte),
                    node.start_point.row + 1,
                )
            )
        elif node.type == "namespace_definition":
            if (body := node.child_by_field_name("body")) is not None:
                stack.append((body, in_string))
        elif node.type in _NAME_NODES:
            _collect_name(node, in_string, offset, uses, exclusions)
        elif node.named_child_count:
            in_string = in_string or node.type in _STRING_NODES
            stack.extend((child, in_string) for child in reversed(node.named_children))
    return PhpBlock(offset(start), offset(end), statements, uses, exclusions)


def _namespace_header(node: Node, offset: Callable[[int], int]) -> tuple[int, int]:
    """Locate the header without masking the namespace body or its comments."""
    if node.child_by_field_name("body") is None:
        return offset(node.start_byte), offset(node.end_byte)
    name = node.child_by_field_name("name") or node.child(0)
    return offset(node.start_byte), offset(name.end_byte if name else node.start_byte)


def collect_php_syntax(
    root: Node, content: str, *, analyze_usage: bool
) -> tuple[list[PhpBlock], list[tuple[int, int]]]:
    """Collect scope-local usage and exact namespace header spans for masking."""
    offset = _character_offsets(content)
    headers = [
        _namespace_header(node, offset)
        for node in root.named_children
        if node.type == "namespace_definition"
    ]
    blocks = (
        [
            _collect_block(start, end, nodes, offset)
            for start, end, nodes in _namespace_scopes(root)
        ]
        if analyze_usage
        else []
    )
    return blocks, headers
