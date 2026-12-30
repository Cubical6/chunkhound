"""Import resolution service for deep research synthesis.

This module provides utilities for resolving import statements to their source files
by delegating to language-specific import resolution logic in parser mappings.

The ImportResolverService uses the existing tree-sitter parser infrastructure to
extract imports and then calls language-specific resolvers to map imports to file paths.

Architecture:
- Extract imports using ImportContextService (via tree-sitter parsers)
- Resolve each import using LanguageMapping.resolve_import_paths()
- Cache resolved imports to avoid redundant resolution
- Handle external imports gracefully (returns empty list, skipped from results)

Usage:
    service = ImportResolverService(parser_factory)

    # Resolve all imports in a file
    paths = await service.resolve_imports(
        file_path="src/main.py",
        content="import os\\nfrom pathlib import Path",
        base_dir=Path("/project")
    )

    # Clear cache when needed
    service.clear_cache()
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.parsers.mappings.php import PHPMapping
from chunkhound.parsers.mappings.php_psr4 import (
    ClassUseResolution,
    resolve_class_use_details,
)
from chunkhound.parsers.parser_factory import ParserFactory
from chunkhound.services.research.shared.import_context import ImportContextService


@dataclass(frozen=True)
class ImportResolution:
    """Keep a statement’s paths and names together for research prioritization."""

    resolution: ClassUseResolution
    composer_names: tuple[str, ...] = ()


class ImportResolverService:
    """Resolve import statements to source file paths."""

    def __init__(self, parser_factory: ParserFactory):
        """Initialize import resolver service.

        Args:
            parser_factory: Factory for creating parsers
        """
        self._parser_factory = parser_factory
        self._import_context_service = ImportContextService(parser_factory)
        self._resolution_cache: dict[tuple[Path, str, str], ImportResolution] = {}

    async def resolve_imports(
        self,
        file_path: str,
        content: str,
        base_dir: Path,
    ) -> list[Path]:
        """Resolve all imports in a file to their source file paths.

        Extracts import statements using ImportContextService, then resolves each
        import to a file path using language-specific mapping logic.

        Args:
            file_path: File path (for language detection and caching)
            content: File content to parse
            base_dir: Project root directory for import resolution

        Returns:
            List of resolved file paths (external/unresolvable imports skipped)

        Examples:
            >>> service = ImportResolverService(parser_factory)
            >>> paths = await service.resolve_imports(
            ...     "src/main.py",
            ...     "import utils\\nfrom pathlib import Path",
            ...     Path("/project")
            ... )
            >>> paths
            [Path('/project/src/utils.py')]  # pathlib is external, skipped
        """
        statements = await self.resolve_import_details(file_path, content, base_dir)
        paths: list[Path] = []
        for statement in statements:
            result = statement.resolution
            paths.extend(result.found_today)
            paths.extend(dict.fromkeys(result.found_new))
        return paths

    async def resolve_import_details(
        self, file_path: str, content: str, base_dir: Path
    ) -> list[ImportResolution]:
        """Keep priority and unresolved names in statement order."""
        project_root = base_dir.absolute()
        # Language detection reads some files, and mappings anchor dotted imports
        # to source_file.parent. A relative database path would make both use the
        # process working directory instead of the project root.
        source_file = Path(file_path)
        if not source_file.is_absolute():
            source_file = project_root / source_file
        source_path = str(source_file)
        import_statements = self._import_context_service.get_file_imports(
            source_path, content
        )

        if not import_statements:
            logger.debug(f"No imports found in {file_path}")
            return []

        # Create parser for this file to get language mapping
        parser: Any = self._parser_factory.create_parser_for_file(source_file)

        # Check if parser has extractor with mapping
        if not hasattr(parser, "extractor") or not hasattr(parser.extractor, "mapping"):
            logger.debug(f"Parser lacks mapping for import resolution: {file_path}")
            return []

        mapping = parser.extractor.mapping

        # Resolve each import
        results: list[ImportResolution] = []
        for import_text in import_statements:
            cache_key = (project_root, source_path, import_text)
            cached = self._resolution_cache.get(cache_key)
            if cached is None:
                try:
                    cached = self._resolve_statement(
                        mapping, import_text, project_root, source_file
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to resolve import '{import_text}' in {file_path}: {e}"
                    )
                    cached = ImportResolution(ClassUseResolution())
                self._resolution_cache[cache_key] = cached
            results.append(cached)

        return results

    @staticmethod
    def _resolve_statement(
        mapping: Any, text: str, base_dir: Path, source_file: Path
    ) -> ImportResolution:
        """Distinguish PHP class hits from existing path-based imports."""
        if isinstance(mapping, PHPMapping) and text.lstrip()[:3].lower() == "use":
            names: list[str] = []
            result = resolve_class_use_details(
                text, base_dir, source_file, resolved_names=names
            )
            return ImportResolution(result, tuple(names))
        paths = mapping.resolve_import_paths(text, base_dir, source_file)
        return ImportResolution(ClassUseResolution(found_today=tuple(paths)))

    def clear_cache(self) -> None:
        """Clear all caches (import extraction and resolution).

        Useful for freeing memory after synthesis or when file contents
        may have changed.
        """
        import_cache_size = len(self._import_context_service._import_cache)
        resolution_cache_size = len(self._resolution_cache)

        self._import_context_service.clear_cache()
        self._resolution_cache.clear()

        logger.debug(
            f"Cleared import resolver caches "
            f"(imports: {import_cache_size}, resolutions: {resolution_cache_size})"
        )
