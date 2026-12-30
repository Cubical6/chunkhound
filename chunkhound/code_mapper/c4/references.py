"""Disk-only static references, retaining filtered evidence without a ceiling."""

import ast
import asyncio
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.code_mapper.c4.codeboarding import (
    SourceInspector,
    infer_bases_from_line,
)
from chunkhound.code_mapper.c4.model import Reference, ReferenceKind, ReferenceStatus
from chunkhound.code_mapper.c4.php_usage import (
    PhpBlock,
    PhpUse,
    collect_php_syntax,
    mask_ranges,
)
from chunkhound.core.detection.language_detector import detect_language
from chunkhound.core.types.common import Language
from chunkhound.parsers.mappings.php_names import (
    ImportKind,
    PhpImport,
    class_name_key,
    imports_from_statement,
    names_from_tree,
    split_use_statement,
)
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.parsers.universal_engine import UniversalConcept
from chunkhound.services.research.shared.import_context import ImportContextService

_JS = frozenset({Language.JAVASCRIPT, Language.JSX, Language.TYPESCRIPT, Language.TSX})
_INSPECTED = _JS | {Language.PYTHON, Language.PHP}
_MODULE = re.compile(r"""(?:from\s*|require\s*\(\s*|import\s*)['"]([^'"]+)['"]""")


@dataclass(frozen=True)
class ReferenceScan:
    references: list[Reference]
    imports_only_files: frozenset[str]
    external_sites: dict[str, list[tuple[str, int]]]


@dataclass(frozen=True)
class _Import:
    text: str
    line: int
    start: int
    end: int


@dataclass(frozen=True)
class _Binding:
    target: str
    status: ReferenceStatus


def _python_import(text: str) -> ast.Import | ast.ImportFrom | None:
    try:
        node = ast.parse(text.strip()).body[0]
    except (SyntaxError, IndexError):
        return None
    return node if isinstance(node, (ast.Import, ast.ImportFrom)) else None


def bound_names(language: Language, import_text: str) -> list[str]:
    """Names introduced by an import, not the symbols on its remote side."""
    if language == Language.PYTHON:
        node = _python_import(import_text)
        if node is None:
            return []
        return [
            alias.asname
            or (
                alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name
            )
            for alias in node.names
            if alias.name != "*"
        ]
    if language in _JS:
        return _js_bound_names(import_text)
    if language == Language.PHP:
        match = re.match(r"\s*use\s+(?:(?:function|const)\s+)?(.+?);?\s*$", import_text)
        if match:
            return [
                part.strip().split()[-1].rsplit("\\", 1)[-1]
                for part in match[1].rstrip(";").split(",")
            ]
    return []


def _js_bound_names(text: str) -> list[str]:
    # A re-export introduces no local callable binding.
    if text.lstrip().startswith("export"):
        return []
    match = re.match(r"\s*import\s+(?:type\s+)?(.+?)\s+from\b", text, re.DOTALL)
    if match is None:
        return []
    clause = match[1].strip()
    names = []
    default = re.match(r"^([\w$]+)(?:\s*,|$)", clause)
    if default:
        names.append(default[1])
    namespace = re.search(r"\*\s+as\s+([\w$]+)", clause)
    if namespace:
        names.append(namespace[1])
    named = re.search(r"\{(.*?)\}", clause, re.DOTALL)
    if named:
        for item in named[1].split(","):
            words = item.strip().split()
            if words:
                names.append(words[-1])
    return names


def package_root(language: Language, import_text: str) -> str | None:
    """Return an external package key; relative and Python stdlib imports have none."""
    if language == Language.PYTHON:
        node = _python_import(import_text)
        if node is None or (isinstance(node, ast.ImportFrom) and node.level):
            return None
        module = node.module if isinstance(node, ast.ImportFrom) else node.names[0].name
        root = (module or "").split(".")[0]
        return root if root and root not in sys.stdlib_module_names else None
    if language in _JS:
        return _js_package_root(import_text)
    if language == Language.PHP:
        match = re.match(r"\s*use\s+(?:(?:function|const)\s+)?([\w\\]+)", import_text)
        if match:
            return "\\".join(match[1].lstrip("\\").split("\\")[:2])
    return None


def _js_package_root(text: str) -> str | None:
    match = _MODULE.search(text)
    if match is None or match[1].startswith((".", "/", "node:")):
        return None
    parts = match[1].split("/")
    return "/".join(parts[:2]) if parts[0].startswith("@") else parts[0]


def _import_parts(language: Language, text: str) -> list[str]:
    """Resolve each binding independently so multi-imports cannot cross-link."""
    if language == Language.PHP:
        parts = split_use_statement(text)
        return [text] if parts is None else parts
    node = _python_import(text) if language == Language.PYTHON else None
    if node is not None:
        parts = []
        for alias in node.names:
            cloned = ast.alias(name=alias.name, asname=alias.asname)
            statement = (
                ast.Import(names=[cloned])
                if isinstance(node, ast.Import)
                else ast.ImportFrom(
                    module=node.module, names=[cloned], level=node.level
                )
            )
            parts.append(ast.unparse(statement))
        return parts
    if language == Language.GO and "(" in text:
        return ["import " + value for value in re.findall(r'"[^"\n]+"', text)]
    return [text]


def _locate_imports(content: str, imports: list[tuple[int, str]]) -> list[_Import]:
    """Locate text spans for masking without inferring citation lines from text."""
    if not imports:
        return []

    line_starts = [0]
    line_starts.extend(index + 1 for index, char in enumerate(content) if char == "\n")
    sites = []
    for line, text in imports:
        if not 1 <= line <= len(line_starts):
            continue
        line_end = line_starts[line] if line < len(line_starts) else len(content)
        # Allow multiline imports, but only matches that start on the parser's line.
        start = content.find(text, line_starts[line - 1], line_end + len(text) - 1)
        if start < 0:
            logger.debug("Import text not found on line {}: {}", line, text)
            continue
        sites.append(_Import(text, line, start, start + len(text)))
    return sorted(sites, key=lambda site: (site.start, site.end))


def _js_ast_imports(content: str, tree: Any) -> list[_Import]:
    """Read JS-family import syntax absent from the shared IMPORT concept."""
    if tree is None:
        return []
    raw = content.encode("utf-8")
    sites = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "import_statement" or (
            node.type == "export_statement"
            and node.child_by_field_name("source") is not None
        ):
            start = len(raw[: node.start_byte].decode("utf-8"))
            text = raw[node.start_byte : node.end_byte].decode("utf-8")
            sites.append(
                _Import(text, node.start_point.row + 1, start, start + len(text))
            )
            continue
        stack.extend(reversed(node.named_children))
    return sites


def _type_checking_lines(content: str) -> set[int]:
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return set()
    lines: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        test = node.test
        if (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        ):
            for statement in node.body:
                lines.update(
                    range(
                        statement.lineno, (statement.end_lineno or statement.lineno) + 1
                    )
                )
    return lines


def _status(
    language: Language,
    site: _Import,
    names: list[str],
    body: str,
    type_lines: set[int],
    path: Path,
) -> ReferenceStatus:
    if site.line in type_lines or re.match(r"\s*import\s+type\b", site.text):
        return "type_only"
    if path.name in {"__init__.py", "index.ts"} or site.text.lstrip().startswith(
        "export"
    ):
        return "counts"
    if language not in _INSPECTED or not names:
        return "counts"
    return (
        "counts"
        if any(
            re.search(r"(?<![\w$])" + re.escape(name) + r"(?![\w$])", body)
            for name in names
        )
        else "unused"
    )


def _reference(
    source: str, line: int, target: str, kind: ReferenceKind, status: ReferenceStatus
) -> Reference:
    return Reference.model_validate(
        {
            "relation": None,
            "from": source,
            "line": line,
            "to": target,
            "kind": kind,
            "status": status,
        }
    )


@dataclass(frozen=True)
class _Source:
    path: Path
    relative: str
    language: Language


def _resolve_targets(
    source: _Source,
    line: int,
    part: str,
    mapping: Any,
    root: Path,
    external_sites: dict[str, list[tuple[str, int]]],
    declaring_files: set[str] | None = None,
) -> list[str]:
    """Resolve one binding while preserving ambiguous local names as unresolved."""
    # The same mapping entry point as ImportResolverService, per statement so
    # each binding retains its own target and evidence location.
    try:
        paths = mapping.resolve_import_paths(part, root, source.path)
    except Exception as exc:
        logger.debug("Cannot resolve import at {}:{}: {}", source.relative, line, exc)
        return []
    targets = list(
        dict.fromkeys(
            p.resolve().relative_to(root).as_posix()
            for p in paths
            if p.resolve().is_relative_to(root)
        )
    )
    if targets:
        return targets
    if declaring_files:
        return list(declaring_files) if len(declaring_files) == 1 else []
    package = package_root(source.language, part)
    if package is None:
        return []
    location = (source.relative, line)
    locations = external_sites.setdefault(package, [])
    if location not in locations:
        locations.append(location)
    return ["package:" + package]


def _import_references(
    source: _Source,
    content: str,
    sites: list[_Import],
    mapping: Any,
    root: Path,
    external_sites: dict[str, list[tuple[str, int]]],
) -> tuple[list[Reference], dict[str, _Binding]]:
    """Resolve imports and their statuses while the source text is available."""
    body = content
    for site in reversed(sites):
        body = body[: site.start] + " " * (site.end - site.start) + body[site.end :]
    type_lines = (
        _type_checking_lines(content) if source.language == Language.PYTHON else set()
    )
    references = []
    bindings = {}
    for site in sites:
        for part in _import_parts(source.language, site.text):
            names = bound_names(source.language, part)
            status = _status(
                source.language, site, names, body, type_lines, source.path
            )
            targets = _resolve_targets(
                source, site.line, part, mapping, root, external_sites
            )
            for target in targets:
                references.append(
                    _reference(source.relative, site.line, target, "import", status)
                )
            if len(targets) == 1:
                bindings.update({name: _Binding(targets[0], status) for name in names})
    return references, bindings


def _call_binding(
    inspector: SourceInspector,
    path: Path,
    line: int,
    column: int,
    source_line: str,
    bindings: dict[str, _Binding],
) -> _Binding | None:
    name = inspector.identifier_at(path, line - 1, column - 1)
    # Inspector positions name the member in `module.call()`. Only a simple
    # imported receiver can bind it; `unknown().call()` must not be guessed.
    prefix = source_line.encode("utf-16-le")[: (column - 1) * 2].decode("utf-16-le")
    receiver = re.search(r"([\w$]+)(?:(?:\.|::)[\w$]+)*(?:\.|::)\s*$", prefix)
    if receiver:
        return bindings.get(receiver[1])
    if prefix.rstrip().endswith((".", "::")):
        return None
    return bindings.get(name) if name else None


def _usage_references(
    inspector: SourceInspector,
    path: Path,
    relative: str,
    language: Language,
    content: str,
    bindings: dict[str, _Binding],
) -> list[Reference]:
    lines = content.splitlines()
    references = []
    for site in inspector.find_call_sites(path):
        binding = _call_binding(
            inspector, path, site.line, site.column, lines[site.line - 1], bindings
        )
        if binding:
            references.append(
                _reference(relative, site.line, binding.target, "call", binding.status)
            )
    for line, bases in _bases_by_line(inspector, path, language, lines):
        for base in bases:
            name = re.split(r"[.\[]", base)[0]
            binding = bindings.get(name)
            if binding:
                references.append(
                    _reference(
                        relative, line, binding.target, "inherit", binding.status
                    )
                )
    return references


def _bases_by_line(
    inspector: SourceInspector, path: Path, language: Language, lines: list[str]
) -> list[tuple[int, list[str]]]:
    if language == Language.PYTHON:
        return [(i, infer_bases_from_line(line)) for i, line in enumerate(lines, 1)]
    result = []
    cursor = 0
    for name, bases in inspector.find_type_bases(path):
        pattern = re.compile(r"\b(?:class|interface)\s+" + re.escape(name) + r"\b")
        for index in range(cursor, len(lines)):
            if pattern.search(lines[index]):
                result.append((index + 1, bases))
                cursor = index + 1
                break
    return result


@dataclass(frozen=True)
class _PhpPart:
    line: int
    end: int
    text: str
    item: PhpImport | None
    block: int | None
    status: ReferenceStatus


@dataclass(frozen=True)
class _PhpSource:
    source: _Source
    mapping: Any
    uses_by_block: list[list[PhpUse]]
    parts: list[_PhpPart]
    imports_only: bool


def _php_parts(site: _Import) -> list[tuple[str, PhpImport | None]]:
    """Pair each resolver statement with its parsed binding, if recognized."""
    if site.text.lstrip()[:3].lower() == "use":
        items = imports_from_statement(site.text)
        if items:
            return [(item.canonical_statement(), item) for item in items]
    return [(part, None) for part in _import_parts(Language.PHP, site.text)]


def _prepare_php_parts(
    path: Path,
    content: str,
    sites: list[_Import],
    blocks: list[PhpBlock],
    headers: list[tuple[int, int]],
) -> list[_PhpPart]:
    """Determine import statuses before discarding the source text and spans."""
    block_by_start = {
        statement.start: index
        for index, block in enumerate(blocks)
        for statement in block.statements
    }
    body = mask_ranges(content, headers + [(site.start, site.end) for site in sites])
    bodies: dict[tuple[int, ImportKind], str] = {}
    prepared = []
    for site in sites:
        block = block_by_start.get(site.start)
        for text, item in _php_parts(site):
            if item is not None and block is not None:
                names = [item.alias]
                key = (block, item.kind)
                if key not in bodies:
                    bodies[key] = blocks[block].status_body(body, item.kind)
                status_body = bodies[key]
            else:
                names = bound_names(Language.PHP, text)
                status_body = body
            status = _status(Language.PHP, site, names, status_body, set(), path)
            prepared.append(_PhpPart(site.line, site.end, text, item, block, status))
    return prepared


def _prepare_php(
    source: _Source, content: str, parser: Any, mapping: Any
) -> tuple[_PhpSource, list[str]]:
    """Extract declarations, imports and usage facts from a single file parse."""
    raw = content.encode("utf-8")
    tree = parser.engine.parse_to_ast(content)
    root = tree.root_node
    valid = not root.has_error
    chunks = parser.extractor.extract_concept(root, raw, UniversalConcept.IMPORT)
    has_uses = any(
        chunk.language_node_type == "namespace_use_declaration" for chunk in chunks
    )
    blocks, headers = collect_php_syntax(
        root, content, analyze_usage=valid and has_uses
    )
    # Keep the existing extraction of includes and the recovered import text
    # for damaged files. Namespace headers are only needed for masking.
    imports = list(
        dict.fromkeys(
            (chunk.start_line, chunk.content)
            for chunk in chunks
            if chunk.language_node_type != "namespace_definition"
            and (not blocks or chunk.language_node_type != "namespace_use_declaration")
        )
    )
    sites = _locate_imports(content, imports)
    for block in blocks:
        for statement in block.statements:
            start, end = statement.start, statement.end
            sites.append(_Import(content[start:end], statement.line, start, end))
    sites.sort(key=lambda site: (site.start, site.end))
    declarations, _ = names_from_tree(root)
    if not valid:
        logger.debug("Skipping usage analysis of unparsable file {}", source.relative)
    prepared = _PhpSource(
        source,
        mapping,
        [block.uses for block in blocks],
        _prepare_php_parts(source.path, content, sites, blocks, headers)
        if sites
        else [],
        not valid and bool(sites or headers),
    )
    return prepared, [
        class_name_key(declaration.full_name) for declaration in declarations
    ]


def _php_references(
    php: _PhpSource,
    root: Path,
    external_sites: dict[str, list[tuple[str, int]]],
    declarations: dict[str, set[str]],
) -> list[Reference]:
    """Resolve PHP imports and usages by scope and kind after collecting all types."""
    bindings: dict[tuple[int, ImportKind, str], tuple[_Binding, int]] = {}
    references = []
    for part in php.parts:
        item, block = part.item, part.block
        declaring_files = (
            declarations.get(class_name_key(item.full_name))
            if item is not None and item.kind == "class"
            else None
        )
        targets = _resolve_targets(
            php.source,
            part.line,
            part.text,
            php.mapping,
            root,
            external_sites,
            declaring_files,
        )
        for target in targets:
            references.append(
                _reference(
                    php.source.relative, part.line, target, "import", part.status
                )
            )
        if item is not None and block is not None and len(targets) == 1:
            bindings[block, item.kind, item.alias] = (
                _Binding(targets[0], part.status),
                part.end,
            )
    for index, uses in enumerate(php.uses_by_block):
        for use in uses:
            resolved = bindings.get((index, use.kind, use.alias))
            if resolved is None:
                continue
            binding, import_end = resolved
            if use.start < import_end:
                continue
            if use.qualified and not binding.target.startswith("package:"):
                continue
            references.append(
                _reference(
                    php.source.relative,
                    use.line,
                    binding.target,
                    use.relation,
                    binding.status,
                )
            )
    return references


class _Scanner:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.factory = ParserFactory()
        self.imports = ImportContextService(self.factory)
        self.declarations: dict[str, set[str]] = {}

    def scan_file(
        self, relative: str, external_sites: dict[str, list[tuple[str, int]]]
    ) -> _PhpSource | tuple[list[Reference], bool]:
        """Finish ordinary files immediately and keep only resolvable PHP facts."""
        path = self.root / relative
        content = path.read_text(encoding="utf-8")
        source = _Source(path, relative, detect_language(path))
        parser: Any = self.factory.create_parser_for_file(path)
        mapping = getattr(getattr(parser, "extractor", None), "mapping", None)
        if mapping is None:
            return [], False
        if source.language == Language.PHP:
            prepared, declarations = _prepare_php(source, content, parser, mapping)
            if declarations:
                real_path = path.resolve()
                if real_path.is_relative_to(self.root):
                    declared_in = real_path.relative_to(self.root).as_posix()
                    for name in declarations:
                        self.declarations.setdefault(name, set()).add(declared_in)
            return prepared
        return self._scan_non_php(source, content, parser, mapping, external_sites)

    def _scan_non_php(
        self,
        source: _Source,
        content: str,
        parser: Any,
        mapping: Any,
        external_sites: dict[str, list[tuple[str, int]]],
    ) -> tuple[list[Reference], bool]:
        """Resolve imports and usage without retaining the inspector's file cache."""
        path, relative, language = source.path, source.relative, source.language
        imports = self.imports.get_file_imports_with_lines(str(path), content) or []
        tree = None
        try:
            if language in _INSPECTED:
                tree = parser.engine.parse_to_ast(content)
        except Exception as exc:
            logger.debug("Cannot parse {} for usage analysis: {}", relative, exc)
        sites = (
            _js_ast_imports(content, tree)
            if not imports and language in _JS
            else _locate_imports(content, imports)
        )
        references, bindings = _import_references(
            source, content, sites, mapping, self.root, external_sites
        )
        if language not in _INSPECTED:
            return references, True
        try:
            if tree is None or tree.root_node.has_error:
                logger.debug("Skipping usage analysis of unparsable file {}", relative)
                return references, bool(sites)
            references.extend(
                _usage_references(
                    SourceInspector(), path, relative, language, content, bindings
                )
            )
        except Exception as exc:
            logger.debug("Skipping usage analysis of {}: {}", relative, exc)
            return references, bool(sites)
        return references, False


def _scan_references(project_root: Path, files: Sequence[str]) -> ReferenceScan:
    """Collect file evidence before resolving against the complete scan scope."""
    scanner = _Scanner(project_root.resolve())
    ordered_evidence: dict[str, _PhpSource | dict[str, list[tuple[str, int]]]] = {}
    references: list[Reference] = []
    imports_only: set[str] = set()
    for relative in sorted(set(files)):
        file_external: dict[str, list[tuple[str, int]]] = {}
        try:
            result = scanner.scan_file(relative, file_external)
        except Exception as exc:
            logger.debug("Skipping static analysis of {}: {}", relative, exc)
        else:
            if isinstance(result, _PhpSource):
                ordered_evidence[relative] = result
            else:
                found, limited = result
                references.extend(found)
                if limited:
                    imports_only.add(relative)
        if file_external:
            ordered_evidence[relative] = file_external

    external_sites: dict[str, list[tuple[str, int]]] = {}
    # Merge already-resolved evidence alongside PHP in file order, so both
    # package insertion order and the order of its sites stay unchanged.
    for relative, evidence in ordered_evidence.items():
        if not isinstance(evidence, _PhpSource):
            for package, locations in evidence.items():
                external_sites.setdefault(package, []).extend(locations)
            continue
        try:
            references.extend(
                _php_references(
                    evidence, scanner.root, external_sites, scanner.declarations
                )
            )
        except Exception as exc:
            logger.debug("Skipping static analysis of {}: {}", relative, exc)
            continue
        if evidence.imports_only:
            imports_only.add(relative)
    references.sort(key=lambda r: (r.from_file, r.line, r.to, r.kind, r.status))
    return ReferenceScan(references, frozenset(imports_only), external_sites)


async def scan_references(*, project_root: Path, files: Sequence[str]) -> ReferenceScan:
    """Analyze all supplied source files off the event loop, without a database."""
    return await asyncio.to_thread(_scan_references, project_root, files)
