"""Indexing coordinator service for ChunkHound - orchestrates indexing workflows.

# FILE_CONTEXT: Central orchestrator for the parse→chunk→embed→store pipeline
# ROLE: Coordinates complex multi-phase workflows with parallel batch processing
# CONCURRENCY: Parsing parallelized across CPU cores, storage remains single-threaded
# PERFORMANCE: Smart chunk diffing preserves existing embeddings (10x speedup)
#
# PERFORMANCE TUNING:
# - File batch processing scales workers based on file count (100/1000 thresholds)
#   to balance parallelism overhead vs throughput
# - Directory discovery uses parallel mode only when ≥4 top-level dirs
# - Worker limits (4/8/16) prevent resource exhaustion on high-core machines
# - See module constants below for tunable parameters
"""

import asyncio
import multiprocessing
import os
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import ExitStack, suppress
from contextvars import ContextVar
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypedDict, cast

if TYPE_CHECKING:
    from chunkhound.services.directory_indexing_service import IndexingStats

from loguru import logger
from rich.progress import Progress, TaskID

from chunkhound.core.detection import detect_language
from chunkhound.core.diagnostics.batch_metrics import BatchMetricsCollector
from chunkhound.core.exceptions import DiskUsageLimitExceededError, RustPipelineError
from chunkhound.core.models import Chunk, File
from chunkhound.core.types.common import FilePath, Language
from chunkhound.core.utils import estimate_tokens_chunking
from chunkhound.core.utils.disk_usage import (
    check_disk_usage_limit,
    check_embedding_disk_usage_limit,
)
from chunkhound.core.utils.path_utils import cleanup_scope_for, get_relative_path_safe
from chunkhound.interfaces.database_provider import DatabaseProvider
from chunkhound.interfaces.embedding_provider import APIEmbeddingProvider
from chunkhound.parsers.chunk_splitter import (
    CASTConfig,
    ChunkMetrics,
    ChunkSplitter,
    chunk_to_universal,
    universal_to_chunk,
)
from chunkhound.parsers.universal_parser import UniversalParser
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseOperationTimeoutError,
    DatabaseRustPipelineInProgressError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.utils.duckdb_paths import is_memory_db_path

# File pattern utilities for directory discovery
from chunkhound.utils.file_patterns import (
    _heavy_dirs_to_skip,
    load_gitignore_patterns,
    passes_extension_filter,
    prepare_extension_filter,
    walk_directory_tree,
    walk_subtree_worker,
)
from chunkhound.utils.hashing import compute_file_hash
from chunkhound.utils.logging_guard import log_if_not_mcp
from chunkhound.utils.mtime import clamp_mtime
from chunkhound.utils.parent_watch import exit_when_parent_dies

from .base_service import BaseService
from .chunk_cache_service import ChunkCacheService
from .empty_discovery import warn_on_empty_discovery
from .index_gaps import IndexGapState
from .parsed_file_result import ParsedFileResult
from .progress_utils import _update_speed_field
from .realtime_path_filter import RealtimePathFilter
from .rust_incremental_precheck import RustRunPlan, plan_rust_run

_GITIGNORE_GLOB_CHARACTERS = "*?[]{}\\"
_GITIGNORE_LITERAL_ESCAPES = str.maketrans({char: f"[{char}]" for char in "*?[{}"})


def _progress_info(stored: int, skipped: int, errs: int, chunks: int) -> str:
    return f"stored {stored} | skipped {skipped} | err {errs} | {chunks} chunks"


class _IgnoreMatcher(Protocol):
    def matches(self, path: Path, is_dir: bool = False) -> bool: ...


class _RepoRootProbeOptions(TypedDict, total=False):
    """Optional traversal constraints for probing additional boundaries."""

    config_negations: tuple[str, ...]
    heavy_dirs: tuple[str, ...]


_RepoRootCacheKey = tuple[
    str, tuple[str, ...], bool, bool, tuple[str, ...], tuple[str, ...]
]
_RepoRootsCache = dict[_RepoRootCacheKey, list[Path]]

# An overlapping scan keeps its own cache so its guard sees every root it found.
_active_repo_roots_cache: ContextVar[_RepoRootsCache | None] = ContextVar(
    "active_repo_roots_cache", default=None
)


class DiscoveryResult(list[Path]):
    """Discovered files, plus whether the tree could be enumerated completely.

    A ``list`` subclass so existing callers (and the discovery cache) keep
    treating it as a plain list. ``incomplete`` is the signal that stops a run
    from deleting orphan rows it merely failed to read. It is per-call state
    returned by every discovery path — not a coordinator attribute — so two
    concurrent runs on one coordinator cannot race on it.
    """

    incomplete: bool

    def __init__(
        self,
        files: list[Path],
        *,
        incomplete: bool = False,
        needs_walk: bool = False,
        notice_paths: dict[Path, bool] | None = None,
    ) -> None:
        """Carry live notice paths, each marked as a directory or a file entry."""
        super().__init__(files)
        self.incomplete = incomplete
        self.needs_walk = needs_walk
        self.notice_paths = notice_paths if notice_paths is not None else {}


def _mem_available_bytes() -> int:
    """Return available memory in bytes, or 0 if unavailable."""
    try:
        import psutil

        return int(getattr(psutil.virtual_memory(), "available", 0)) or 0
    except Exception:
        pass
    try:
        with open("/proc/meminfo", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024  # kB → B
    except Exception:
        pass
    return 0


# Fallback CPU count when os.cpu_count() returns None
DEFAULT_CPU_COUNT = 4


def _normalize_to_path_tuples(
    files: list[Path] | list[tuple[Path, str | None]],
) -> list[tuple[Path, str | None]]:
    """Normalize a bare-path-or-tuple file list to the tuple form.

    Callers accept either representation (see `run_rust_pipeline`),
    but `run_rust_pipeline` and similar single-shape consumers need one
    concrete type. An isinstance check here (rather than relying on static
    narrowing of a union-typed variable across branches) is what actually
    lets mypy verify the result type.
    """
    return [item if isinstance(item, tuple) else (item, None) for item in files]


async def run_batch_compaction_boundary(
    coordinator: "IndexingCoordinator",
    stats: "IndexingStats | None" = None,
) -> None:
    """Run one mandatory batch-compaction boundary and enforce its contract.

    Shared by ``Database.process_directory`` and
    ``DirectoryIndexingService.process_directory``. Raises
    RuntimeError on failure. Skips silently when the provider reports
    compaction as unsupported. Updates ``stats.db_compactions`` when provided.
    """
    compaction = await coordinator.compact_database_with_metrics()
    status = compaction.get("status")
    if status == "success":
        if stats is not None:
            stats.db_compactions += 1
            stats.compaction_ran = True
            # This boundary can run twice per directory index (after
            # chunking, after embeddings) — keep the first before-size and
            # the latest after-size so the reported ratio spans the whole
            # run, not just its final boundary.
            if stats.compaction_size_before is None:
                stats.compaction_size_before = compaction.get("size_before")
            stats.compaction_size_after = compaction.get("size_after")
            before = stats.compaction_size_before
            after = stats.compaction_size_after
            if before and after is not None:
                stats.compaction_reduction_pct = (before - after) / before * 100.0
            else:
                stats.compaction_reduction_pct = 0.0
        return
    if status == "skipped":
        return
    raise RuntimeError(
        f"Batch database compaction failed: {compaction.get('error', compaction)}"
    )


class IndexingCoordinator(BaseService):
    """Coordinates file indexing workflows with parsing, chunking, and embeddings.

    # CLASS_CONTEXT: Orchestrates the three-phase indexing process
    # RELATIONSHIP: Uses -> LanguageParser, ChunkCacheService, DatabaseProvider
    # CONCURRENCY_MODEL:
    #   - Parse: CPU-bound, can parallelize across files
    #   - Embed: IO-bound, rate-limited batching
    #   - Store: Serial execution required (DB constraint)
    # TRANSACTION_SAFETY: All DB operations wrapped in transactions
    """

    def __init__(
        self,
        database_provider: DatabaseProvider,
        base_directory: Path,
        embedding_provider: APIEmbeddingProvider | None = None,
        language_parsers: dict[Language, UniversalParser] | None = None,
        progress: Progress | None = None,
        config: Any | None = None,
    ):
        """Initialize indexing coordinator.

        Args:
            database_provider: Database provider for persistence
            base_directory: Base directory for path normalization (always set)
            embedding_provider: Optional embedding provider for vector generation
            language_parsers: Optional mapping of language to parser implementations
            progress: Optional Rich Progress instance for hierarchical progress display
            config: Optional configuration object with indexing settings
        """
        super().__init__(database_provider)
        self.index_gaps = IndexGapState()
        self._embedding_provider = embedding_provider
        self.progress = progress
        self._language_parsers = language_parsers or {}
        self.config = config

        # Performance optimization: shared instances
        self._parser_cache: dict[Language, UniversalParser] = {}

        # Chunk cache service for comparison by content and position
        self._chunk_cache = ChunkCacheService()

        # Chunk size validation (cached for performance)
        self._chunk_validation_config = CASTConfig()
        self._chunk_validation_splitter = ChunkSplitter(self._chunk_validation_config)

        # Per-run cache for repo-aware ignore engines to avoid repeated tree scans
        # Key: (root, tuple(sources), tuple(cfg_excludes), backend, overlay)
        self._ignore_engine_cache: dict[
            tuple[str, tuple[str, ...], tuple[str, ...], str, int],
            _IgnoreMatcher,
        ] = {}

        # Per-run cache for repo root detection to avoid repeated directory walks
        self._repo_roots_cache: _RepoRootsCache = {}
        self._remembered_repo_roots: dict[_RepoRootCacheKey, set[Path]] = {}

        # SECTION: File_Level_Locking
        # CRITICAL: Prevents race conditions during concurrent file processing
        # PATTERN: Lazy lock creation within event loop context
        # WHY: asyncio.Lock() must be created inside the event loop
        self._file_locks: dict[str, asyncio.Lock] = {}
        self._locks_lock = None  # Will be initialized when first needed

        # Base directory for path normalization (immutable after initialization)
        # Store raw path - will resolve at usage time for consistent symlink handling
        self._base_directory: Path = base_directory
        self._root_identity_validated = False
        self._skip_compaction = False
        self._files_seen_during_discovery: set[Path] | None = None

    def _get_relative_path(self, file_path: Path) -> Path:
        """Get relative path, preserving symlink logical paths.

        Uses get_relative_path_safe() which handles Windows 8.3 short names
        and preserves symlink logical paths for git worktree support.
        """
        return get_relative_path_safe(file_path, self._base_directory)

    def _db_base_directory(self, fallback: Path) -> Path:
        """The provider's DB-key root, or *fallback* when the provider lacks it.

        One reader so the realtime and directory paths cannot drift on how
        they read the namespace the DB keys are relative to.
        """
        get_base = getattr(self._db, "get_base_directory", None)
        return get_base() if callable(get_base) else fallback

    def add_language_parser(self, language: Language, parser: UniversalParser) -> None:
        """Add or update a language parser.

        Args:
            language: Programming language identifier
            parser: Parser implementation for the language
        """
        self._language_parsers[language] = parser
        # Clear cache for this language
        if language in self._parser_cache:
            del self._parser_cache[language]

    def get_parser_for_language(self, language: Language) -> UniversalParser | None:
        """Get parser for specified language with caching.

        Args:
            language: Programming language identifier

        Returns:
            Parser instance or None if not supported
        """
        if language not in self._parser_cache:
            if language in self._language_parsers:
                parser = self._language_parsers[language]
                # Parser setup() already called during registration - no need to call again
                self._parser_cache[language] = parser
            else:
                return None

        return self._parser_cache[language]

    def detect_file_language(self, file_path: Path) -> Language | None:
        """Detect programming language from file.

        Uses content-based detection for ambiguous extensions (.m files).

        Args:
            file_path: Path to the file

        Returns:
            Language enum value or None if unsupported
        """
        language = detect_language(file_path)
        return language if language != Language.UNKNOWN else None

    # ------------------------------------------------------------------
    # Global gitignore helper
    # ------------------------------------------------------------------
    def _extend_with_global_gitignore(self, effective_excludes: list[str]) -> None:
        """Add global gitignore patterns to effective_excludes in-place.

        Reads patterns from the user's global gitignore file (core.excludesFile
        or default locations) and extends the provided list.

        Only adds simple exclude patterns. Negation patterns (``!...``) and
        overly broad wildcards like ``**/*`` or ``*`` are skipped because the
        flat exclude list used by ``should_exclude_path`` does not support
        gitignore negation semantics — adding ``**/*`` without its companion
        negations would cause every file to be excluded.
        """
        try:
            from chunkhound.utils.ignore_engine import (
                _collect_global_gitignore_patterns,
            )

            global_pats = _collect_global_gitignore_patterns()
            if global_pats:
                safe_pats = []
                for pat in global_pats:
                    # Skip negation patterns (flat exclude list can't invert)
                    if pat.startswith("!"):
                        continue
                    # Skip overly broad wildcards that would match everything
                    if pat in ("*", "**/*", "**/**", "**"):
                        logger.debug(
                            f"Skipping overly broad global gitignore pattern: {pat}"
                        )
                        continue
                    safe_pats.append(pat)
                if safe_pats:
                    effective_excludes.extend(safe_pats)
        except Exception as e:
            logger.debug(f"Global gitignore not loaded: {e}")

    # ------------------------------------------------------------------
    # Ignore engine caching helpers (per-run, process-local)
    # ------------------------------------------------------------------
    def _engine_cache_key(
        self,
        root: Path,
        sources: list[str],
        cfg: list[str] | tuple[str, ...],
        backend: str = "python",
        overlay: bool | None = None,
    ) -> tuple[str, tuple[str, ...], tuple[str, ...], str, int]:
        return (
            str(root.resolve()),
            tuple(sources),
            tuple(cfg),
            backend,
            1 if overlay else 0,
        )

    def _get_or_build_ignore_engine(
        self,
        root: Path,
        sources: list[str],
        cfg: list[str] | tuple[str, ...],
        backend: str = "python",
        overlay: bool | None = None,
    ) -> _IgnoreMatcher | None:
        key = self._engine_cache_key(root, sources, cfg, backend, overlay)
        eng = self._ignore_engine_cache.get(key)
        if eng is not None:
            return eng
        try:
            from chunkhound.utils.ignore_engine import (
                build_repo_aware_ignore_engine as _bre,
            )

            eng = cast(
                _IgnoreMatcher,
                _bre(
                    root=root,
                    sources=sources,
                    config_exclude=list(cfg),
                    backend=backend,
                    workspace_root_only_gitignore=overlay,
                ),
            )
            self._ignore_engine_cache[key] = eng
            return eng
        except Exception:
            return None

    def _indexing_config_or_none(self) -> Any | None:
        config = getattr(self, "config", None)
        if config is None:
            return None
        return getattr(config, "indexing", None)

    def _ignore_backend_and_overlay(self) -> tuple[str, bool]:
        """The configured gitignore backend and non-repo overlay flag.

        One lookup for every engine the discovery paths build, so a native
        backend cannot reach one path (serial, git, parallel worker) and be
        dropped by another. ``IndexingConfig.workspace_gitignore_nonrepo`` is a
        non-optional ``bool`` defaulting to ``True``; with no config object at
        all, mirror that default rather than inventing a different one.
        """
        idx = self._indexing_config_or_none()
        if idx is None:
            return "python", True
        return (
            getattr(idx, "gitignore_backend", "python"),
            bool(getattr(idx, "workspace_gitignore_nonrepo", False)),
        )

    @staticmethod
    def _prune_gitignored_repo_roots(sources: list[str], backend: str) -> bool:
        """Keep repository boundaries below ignored paths in libgit2 mode."""
        from chunkhound.utils.ignore_engine import native_backend_mode

        return (
            "gitignore" in (sources or []) and native_backend_mode(backend) != "libgit2"
        )

    def _determine_db_batch_size(self, pending_inserts: list[Chunk]) -> int:
        """Compute an insert batch size using env/config or dynamic memory heuristics.

        Priority:
        - Env CHUNKHOUND_DB_BATCH_SIZE when set (>0)
        - Config indexing.db_batch_size when set (>0)
        - Dynamic: use a fraction of available memory with sane limits.
        """
        # 1) Environment override
        try:
            env_bs = int(os.environ.get("CHUNKHOUND_DB_BATCH_SIZE", "0") or "0")
            if env_bs > 0:
                return max(1, min(env_bs, 20000))
        except Exception:
            pass

        # 2) Config override
        try:
            if self.config and getattr(self.config, "indexing", None):
                cfg_bs = int(getattr(self.config.indexing, "db_batch_size", 0) or 0)
                if cfg_bs > 0:
                    return max(1, min(cfg_bs, 20000))
        except Exception:
            pass

        # 3) Dynamic heuristic
        # - Budget 10% of available RAM (min 64MB, max 512MB)
        # - Estimate average bytes per chunk from a sample (code length dominates)
        # - Constrain final batch size to [1000, 20000]
        avail = _mem_available_bytes()
        if avail <= 0:
            # Fallback when unknown: adopt a conservative default
            avail = 512 * 1024 * 1024  # 512MB

        # Budget: 10% of available, clamped
        budget = int(avail * 0.10)
        budget = max(64 * 1024 * 1024, min(budget, 512 * 1024 * 1024))  # 64MB..512MB

        # Estimate bytes per chunk from a small sample (code length dominates payload)
        sample = pending_inserts[: min(200, len(pending_inserts))]
        if not sample:
            return 5000
        total_bytes = 0
        for ch in sample:
            code = getattr(ch, "code", "") or ""
            total_bytes += (
                len(code.encode("utf-8", errors="ignore")) + 256
            )  # overhead estimate
        avg = max(512, total_bytes // len(sample))

        # Compute batch size and clamp
        est = max(1, budget // avg)
        est = max(1000, min(int(est), 20000))
        return est

    async def _get_file_lock(self, file_path: Path) -> asyncio.Lock:
        """Get or create a lock for the given file path.

        # PATTERN: Double-checked locking for thread-safe lazy initialization
        # CONSTRAINT: asyncio.Lock() must be created in event loop context
        # EDGE_CASE: First call initializes _locks_lock itself

        Args:
            file_path: Path to the file

        Returns:
            AsyncIO lock for the file
        """
        # Initialize the locks lock if needed (first time, in event loop context)
        if self._locks_lock is None:
            self._locks_lock = asyncio.Lock()

        # Use resolve() instead of absolute() to handle symlinks consistently
        file_key = str(file_path.resolve())

        # Use the locks lock to ensure thread-safe access to the locks dictionary
        async with self._locks_lock:
            if file_key not in self._file_locks:
                # Create the lock within the event loop context
                self._file_locks[file_key] = asyncio.Lock()
            return self._file_locks[file_key]

    def _cleanup_file_lock(self, file_path: Path) -> None:
        """Remove lock for a file that no longer exists.

        Args:
            file_path: Path to the file
        """
        # Use resolve() instead of absolute() to handle symlinks consistently
        file_key = str(file_path.resolve())
        if file_key in self._file_locks:
            del self._file_locks[file_key]
            logger.debug(f"Cleaned up lock for deleted file: {file_key}")

    async def process_file(
        self, file_path: Path, skip_embeddings: bool = False
    ) -> dict[str, Any]:
        """Process a single file through the complete indexing pipeline.

        Uses the same parser as process_directory, then stores the result
        through the realtime path.

        Args:
            file_path: Path to the file to process
            skip_embeddings: If True, skip embedding generation

        Returns:
            Dictionary with processing results including status, chunks, and embeddings
        """
        if self._files_seen_during_discovery is not None:
            self._files_seen_during_discovery.add(file_path)

        # CRITICAL: File-level locking prevents concurrent async processing
        # PATTERN: All processing happens inside the lock
        # PREVENTS: Race conditions in read-modify-write operations
        file_lock = await self._get_file_lock(file_path)
        async with file_lock:
            if not self._root_identity_validated:
                ensure_root = getattr(self._db, "ensure_indexed_root_identity", None)
                if callable(ensure_root):
                    requested_root = self._db_base_directory(self._base_directory)
                    ensure_root(
                        requested_root=requested_root,
                        allow_claim_if_missing=True,
                    )
                self._root_identity_validated = True

            # Parse the single file through the shared realtime path. Pass the
            # content hash: a None here is stored as content_hash = NULL, which
            # stops the next directory scan's hash-confirm from skipping this
            # file when only its mtime moves (checkout, branch switch, copied
            # index), so the whole file is re-parsed and re-embedded. A path
            # that is gone (realtime delete race) keeps None, so the parse
            # reports it instead of compute_file_hash raising ValueError here.
            content_hash = (
                self._compute_hash_with_fallback(file_path)
                if Path(file_path).is_file()
                else None
            )
            parsed_results = await self._parse_files([(file_path, content_hash)])

            if not parsed_results:
                return {
                    "status": "error",
                    "chunks": 0,
                    "error": "No results from the parse step",
                }

            result = parsed_results[0]

            if result.status == "error":
                logger.warning(f"Parse error for {file_path}: {result.error}")
                return {"status": "error", "chunks": 0, "error": result.error}

            if result.status == "skipped":
                skip_row_written = False
                try:
                    rel = self._get_relative_path(file_path).as_posix()
                    p = Path(file_path)
                    await self._db.record_skipped_file_async(
                        rel,
                        p.name,
                        p.suffix,
                        result.file_size,
                        result.file_mtime,
                        result.language.value if result.language else None,
                        getattr(result, "content_hash", None),
                        result.error or "skipped",
                    )
                    skip_row_written = True
                except DatabaseTemporarilyUnavailableError:
                    # Let realtime retry the skip when the database is available.
                    raise
                except Exception:
                    logger.warning(
                        "Failed to record skipped file in DB; next run will re-evaluate",
                        exc_info=True,
                    )
                return {
                    "status": "skipped",
                    "reason": result.error,
                    "chunks": 0,
                    "skip_row_written": skip_row_written,
                }

            # Store the single file result
            stats = await self._store_parsed_results([result], file_task=None)
            file_id = stats.get("file_id")

            # Check for disk limit exceeded error and raise it immediately
            for error in stats.get("errors", []):
                if isinstance(error, dict) and error.get("disk_limit_exceeded"):
                    raise DiskUsageLimitExceededError(
                        current_size_mb=error["current_size_mb"],
                        limit_mb=error["limit_mb"],
                    )

            # Generate embeddings if needed
            # CRITICAL FIX: Wrap embedding generation in transaction with checkpoint
            # RATIONALE: Embeddings must be checkpointed to be visible to semantic search
            # BUG: Previously inserted into WAL without checkpoint, invisible to queries
            embeddings_generated = 0
            embedding_error = None
            if not skip_embeddings and self._embedding_provider:
                pending = [
                    (chunk.id, chunk.to_dict())
                    for chunk in stats["chunks_needing_embeddings"]
                ]
                updated = {chunk.id: chunk for chunk in stats["updated_chunks"]}
                if updated:
                    try:
                        existing_ids = await asyncio.to_thread(
                            self._db.get_existing_embeddings,
                            list(updated),
                            self._embedding_provider.name,
                            self._embedding_provider.model,
                        )
                    except Exception as e:
                        embedding_error = str(e)
                        logger.error(
                            f"Failed to check existing embeddings for {file_path}: {e}"
                        )
                    else:
                        pending.extend(
                            (chunk_id, chunk.to_dict())
                            for chunk_id, chunk in updated.items()
                            if chunk_id not in existing_ids
                        )
                if pending:
                    try:
                        embeddings_generated = await self._generate_embeddings_batch(
                            pending
                        )
                    except DiskUsageLimitExceededError as e:
                        embedding_error = str(e)
                        logger.warning(embedding_error)
                    except Exception as e:
                        embedding_error = embedding_error or str(e)
                        logger.error(
                            f"Failed to generate embeddings for {file_path}: {e}"
                        )
                        # File chunks are already committed and searchable via regex.
                    else:
                        expected_embeddings = len(pending)
                        if embeddings_generated < expected_embeddings:
                            message = (
                                f"Only generated {embeddings_generated}/"
                                f"{expected_embeddings} embeddings. "
                                "Some chunks may have empty content."
                            )
                            embedding_error = embedding_error or message
                            logger.warning(f"[IndexCoord] {message}")

            return_dict = {
                "status": "success" if not stats["errors"] else "error",
                "chunks": stats["total_chunks"],
                "errors": stats["errors"],
                "embeddings_skipped": skip_embeddings,
                "embeddings_generated": embeddings_generated,
                "embedding_error": embedding_error,
            }

            # Include file_id for single-file operations
            if file_id is not None:
                return_dict["file_id"] = file_id

            if return_dict.get("status") == "error":
                logger.warning(
                    f"Store error for {file_path}: {return_dict.get('errors')}"
                )
            return return_dict

    async def _parse_files(
        self, files: list[tuple[Path, str | None]]
    ) -> list[ParsedFileResult]:
        """Parse files through the same primitive the Rust parse thread uses.

        Single-file today: the bulk path belongs to the Rust pipeline. Kept
        list-shaped so the results/index pairing below cannot drift.
        """
        from chunkhound.pipeline_bridge import (
            _parse_one_file,
            parse_pool_config_from_config,
        )

        cfg = parse_pool_config_from_config(self.config)

        def _stat_and_parse(
            path: Path,
        ) -> tuple[int, float, str, list[dict], str | None, str | None]:
            # Stat on the parse thread, not the event loop: a slow or networked
            # filesystem must not stall realtime/MCP. Keep the stat adjacent to
            # the parse so the stored size/mtime describe the bytes actually
            # parsed, and let OSError propagate so a vanished path becomes a
            # parse error instead of a skip row.
            stat = path.stat()
            language_value, chunks, error, skip = _parse_one_file((str(path), cfg))
            return (
                stat.st_size,
                clamp_mtime(stat.st_mtime),
                language_value,
                chunks,
                error,
                skip,
            )

        results: list[ParsedFileResult] = []
        for file_path, content_hash in files:
            try:
                (
                    file_size,
                    file_mtime,
                    language_value,
                    chunks,
                    error,
                    skip,
                ) = await asyncio.to_thread(_stat_and_parse, file_path)
            except OSError as exc:
                # The path disappeared (or cannot be stat'd) before we read it.
                # Report an error rather than writing a skip row for a file that
                # was never opened.
                results.append(
                    self._build_parsed_file_result(
                        file_path=file_path,
                        content_hash=content_hash,
                        file_size=0,
                        file_mtime=0.0,
                        language_value="",
                        chunks=[],
                        error=str(exc),
                        skip=None,
                    )
                )
                continue
            results.append(
                self._build_parsed_file_result(
                    file_path=file_path,
                    content_hash=content_hash,
                    file_size=file_size,
                    file_mtime=file_mtime,
                    language_value=language_value,
                    chunks=chunks,
                    error=error,
                    skip=skip,
                )
            )
        return results

    def _build_parsed_file_result(
        self,
        *,
        file_path: Path,
        content_hash: str | None,
        file_size: int,
        file_mtime: float,
        language_value: str,
        chunks: list[dict],
        error: str | None,
        skip: str | None,
    ) -> ParsedFileResult:
        """Map the shared parser's 4-tuple onto the store contract.

        Parity rules: skip tokens are
        `Unknown file type`, `binary_file`, `large_config_file`; a timeout is
        recorded as `timeout`, not as the parser's `parse timed out after Ns`
        wording, because the DB skip row and the CLI's timeout prompt key on
        it; skip rows carry the detected language, not UNKNOWN.
        """
        # Reuse the parser's language when it reports one instead of re-detecting.
        # parse_file_callback returns ``lang.value`` for a successful parse and
        # for a large_config_file skip, but an empty string on a timeout and on
        # the binary/unknown skips. Fall back to detection so a timed-out file's
        # skip row still carries its real language (the retired batch path did).
        if language_value:
            try:
                detected = Language(language_value)
            except ValueError:
                detected = Language.UNKNOWN
        else:
            detected = detect_language(file_path)

        if skip is not None:
            return ParsedFileResult(
                file_path=file_path,
                chunks=[],
                language=detected,
                file_size=file_size,
                file_mtime=file_mtime,
                status="skipped",
                error=skip,
                content_hash=None,
            )
        if error is not None:
            from chunkhound.pipeline_bridge import PARSE_TIMEOUT_ERROR_PREFIX

            if error.startswith(PARSE_TIMEOUT_ERROR_PREFIX):
                return ParsedFileResult(
                    file_path=file_path,
                    chunks=[],
                    language=detected,
                    file_size=file_size,
                    file_mtime=file_mtime,
                    status="skipped",
                    error="timeout",
                    content_hash=content_hash,
                )
            return ParsedFileResult(
                file_path=file_path,
                chunks=[],
                language=detected,
                file_size=file_size,
                file_mtime=file_mtime,
                status="error",
                error=error,
                content_hash=content_hash,
            )

        language = Language.from_string(language_value) if language_value else detected
        return ParsedFileResult(
            file_path=file_path,
            chunks=chunks,
            language=language,
            file_size=file_size,
            file_mtime=file_mtime,
            status="success",
            content_hash=content_hash,
        )

    def _check_disk_usage_limit(self) -> DiskUsageLimitExceededError | None:
        """Report whether the database has reached the scan's configured limit."""
        database_config = getattr(self.config, "database", self.config)
        limit_mb = getattr(database_config, "max_disk_usage_mb", None)
        if limit_mb is None:
            return None
        return check_disk_usage_limit(self._db.db_path, limit_mb)

    def _validate_chunk_sizes(self, chunks: list[Chunk]) -> list[Chunk]:
        """Validate and split any oversized chunks before persistence.

        Central guard that catches any parser bypasses. Uses the standard
        ChunkSplitter infrastructure to ensure chunks meet size constraints.

        Args:
            chunks: List of chunks to validate

        Returns:
            List of validated chunks (may include splits of oversized chunks)
        """
        config = self._chunk_validation_config
        splitter = self._chunk_validation_splitter

        result = []
        split_count = 0
        for chunk in chunks:
            metrics = ChunkMetrics.from_content(chunk.code or "")
            estimated_tokens = estimate_tokens_chunking(chunk.code or "")

            # Dual constraint: check BOTH character AND token limits
            chars_exceeded = metrics.non_whitespace_chars > config.max_chunk_size
            tokens_exceeded = estimated_tokens > config.safe_token_limit

            if chars_exceeded or tokens_exceeded:
                # Log individual oversized chunk with debugging context
                preview = (chunk.code or "")[:100].replace("\n", " ").strip()
                if len(chunk.code or "") > 100:
                    preview += "..."
                logger.warning(
                    f"Oversized chunk: {chunk.file_path}"
                    f":{chunk.start_line}-{chunk.end_line} "
                    f"[{chunk.language.value}:{chunk.chunk_type.value}] "
                    f"symbol={chunk.symbol!r} "
                    f"chars={metrics.non_whitespace_chars}/{config.max_chunk_size} "
                    f"tokens={estimated_tokens}/{config.safe_token_limit} "
                    f"preview={preview!r}"
                )
                # Convert to UniversalChunk, validate/split, convert back
                uchunk = chunk_to_universal(chunk)
                split_uchunks = splitter.validate_and_split(uchunk)
                for uc in split_uchunks:
                    result.append(
                        universal_to_chunk(
                            uc,
                            file_path=(
                                Path(chunk.file_path)
                                if chunk.file_path is not None
                                else None
                            ),
                            file_id=chunk.file_id,
                            language=chunk.language,
                        )
                    )
                split_count += len(split_uchunks) - 1
            else:
                result.append(chunk)

        if split_count > 0:
            logger.warning(
                f"Emergency split {split_count} oversized chunks before persistence"
            )
        return result

    async def _store_parsed_results(
        self,
        results: list[ParsedFileResult],
        file_task: TaskID | None = None,
        cumulative_counters: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        """Store all parsed results in database (single-threaded).

        Args:
            results: List of parsed file results from batch processing
            file_task: Optional progress task ID for tracking

        Returns:
            Dictionary with processing statistics. For single-file callers,
            ``stats["file_id"]`` is set when the file was successfully stored.
        """
        stats: dict[str, Any] = {
            "total_files": 0,
            "total_chunks": 0,
            "errors": [],
            "chunks_needing_embeddings": [],
            "updated_chunks": [],
        }

        # Check disk usage limit before storing data
        disk_limit_error = self._check_disk_usage_limit()
        if disk_limit_error:
            # Add disk limit error to stats for consistent error handling
            stats["errors"].append(disk_limit_error.to_error_dict())
            # Return early - don't process any files if disk limit exceeded
            return stats

        # Track file_ids for single-file case
        file_ids: list[int] = []

        # Process each file independently (per-file transaction)
        for result in results:
            # Handle errors
            if result.status == "error":
                stats["errors"].append(
                    {"file": str(result.file_path), "error": result.error}
                )
                if file_task is not None and self.progress:
                    self.progress.advance(file_task, 1)
                    _update_speed_field(self.progress, file_task, "writes/min")
                    if cumulative_counters is not None:
                        cumulative_counters["errors"] = (
                            cumulative_counters.get("errors", 0) + 1
                        )
                        stored = cumulative_counters.get("stored", 0)
                        skipped = cumulative_counters.get("skipped", 0)
                        errs = cumulative_counters.get("errors", 0)
                        chunks_so_far = cumulative_counters.get("chunks", 0)
                        self.progress.update(
                            file_task,
                            info=_progress_info(stored, skipped, errs, chunks_so_far),
                        )
                continue

            # Handle skipped files
            if result.status == "skipped":
                # Track skip reason in stats for single-file case
                if "skip_reason" not in stats:
                    stats["skip_reason"] = result.error
                # Record in DB so change detection bypasses this file on next run
                try:
                    rel = self._get_relative_path(result.file_path).as_posix()
                    p = Path(result.file_path)
                    await self._db.record_skipped_file_async(
                        rel,
                        p.name,
                        p.suffix,
                        result.file_size,
                        result.file_mtime,
                        result.language.value if result.language else None,
                        getattr(result, "content_hash", None),
                        result.error or "skipped",
                    )
                    stats.setdefault("skipped_paths", []).append(
                        (str(result.file_path), result.error)
                    )
                except Exception:
                    logger.warning(
                        "Failed to record skipped file in DB; next run will re-evaluate",
                        exc_info=True,
                    )
                if file_task is not None and self.progress:
                    self.progress.advance(file_task, 1)
                    _update_speed_field(self.progress, file_task, "writes/min")
                    if cumulative_counters is not None:
                        cumulative_counters["skipped"] = (
                            cumulative_counters.get("skipped", 0) + 1
                        )
                        stored = cumulative_counters.get("stored", 0)
                        skipped = cumulative_counters.get("skipped", 0)
                        errs = cumulative_counters.get("errors", 0)
                        chunks_so_far = cumulative_counters.get("chunks", 0)
                        self.progress.update(
                            file_task,
                            info=_progress_info(stored, skipped, errs, chunks_so_far),
                        )
                continue

            # The whole file write is ONE provider operation: a transaction that
            # spans awaits lets a Rust handover close the connection inside it.
            try:
                file_model = File(
                    path=FilePath(self._get_relative_path(result.file_path).as_posix()),
                    size_bytes=result.file_size,
                    mtime=result.file_mtime,
                    language=result.language,
                    content_hash=getattr(result, "content_hash", None),
                )
                file_id, _, inserted, updated = await self._db.store_file_result_async(
                    file_model, partial(self._plan_chunk_changes, result.chunks)
                )

                # Track file_id for single-file case
                file_ids.append(file_id)
                logger.debug(
                    f"Batch inserted {len(inserted)} and updated {len(updated)} "
                    f"chunks for file_id {file_id}"
                )
                stats["chunks_needing_embeddings"].extend(inserted)
                stats["updated_chunks"].extend(updated)
                stats["total_chunks"] += len(inserted) + len(updated)
                # Count this file as processed successfully (stored or updated)
                stats["total_files"] += 1

                # Update progress
                if file_task is not None and self.progress:
                    self.progress.advance(file_task, 1)
                    _update_speed_field(self.progress, file_task, "writes/min")
                    if cumulative_counters is not None:
                        cumulative_counters["stored"] = (
                            cumulative_counters.get("stored", 0) + 1
                        )
                        base = int(cumulative_counters.get("chunks", 0))
                        display_chunks = base + stats["total_chunks"]
                        stored = cumulative_counters.get("stored", 0)
                        skipped = cumulative_counters.get("skipped", 0)
                        errs = cumulative_counters.get("errors", 0)
                        self.progress.update(
                            file_task,
                            info=_progress_info(stored, skipped, errs, display_chunks),
                        )

            except DatabaseTemporarilyUnavailableError:
                # Rejected before it opened anything; callers retry it (the
                # realtime busy-retry for a single file).
                raise
            except Exception as e:
                # The provider operation already rolled back.
                stats["errors"].append({"file": str(result.file_path), "error": str(e)})
                if file_task is not None and self.progress:
                    self.progress.advance(file_task, 1)
                    _update_speed_field(self.progress, file_task, "writes/min")
                    if cumulative_counters is not None:
                        cumulative_counters["errors"] = (
                            cumulative_counters.get("errors", 0) + 1
                        )
                        stored = cumulative_counters.get("stored", 0)
                        skipped = cumulative_counters.get("skipped", 0)
                        errs = cumulative_counters.get("errors", 0)
                        chunks_so_far = cumulative_counters.get("chunks", 0)
                        self.progress.update(
                            file_task,
                            info=_progress_info(stored, skipped, errs, chunks_so_far),
                        )
                continue

        # Update external cumulative counters
        if cumulative_counters is not None:
            cumulative_counters["chunks"] = (
                cumulative_counters.get("chunks", 0) + stats["total_chunks"]
            )
            cumulative_counters["files"] = (
                cumulative_counters.get("files", 0) + stats["total_files"]
            )

        # Expose file_id for single-file callers via the stats dict
        if len(results) == 1 and file_ids and file_ids[0] is not None:
            stats["file_id"] = file_ids[0]
        return stats

    async def process_directory(
        self,
        directory: Path,
        patterns: list[str] | None = None,
        exclude_patterns: list[str] | None = None,
    ) -> dict[str, Any]:
        """Process all supported files in a directory with batch optimization and consistency checks.

        Args:
            directory: Directory path to process
            patterns: Optional file patterns to include
            exclude_patterns: Optional file patterns to exclude

        Returns:
            Dictionary with processing statistics
        """
        # The Rust pipeline cannot open an in-memory database (it opens its
        # own connection, so the data would vanish with the run). `:memory:`
        # is not user-reachable — Config.model_post_init resolves the path —
        # so this only guards direct programmatic construction. Reject it
        # before the identity guard below can claim a sidecar for a root we
        # are about to refuse.
        provider_db_path = getattr(self._db, "db_path", None)
        if provider_db_path is not None and is_memory_db_path(provider_db_path):
            raise ValueError(
                "In-memory databases (`:memory:`) are not supported for bulk "
                "indexing: the Rust pipeline opens its own DuckDB connection "
                "and cannot share an in-memory database. Use a file-backed "
                "DuckDB path (e.g. `--db ./index.duckdb`)."
            )

        # Fail-closed indexed-root identity guard BEFORE any discovery or
        # cleanup. Wrong-root reopens must not do any destructive work.
        # Validate against the provider's authoritative base_directory so the
        # sidecar stays consistent with connect-time validation across
        # normalization differences (e.g. macOS /var ↔ /private/var, Windows
        # 8.3 short-name expansion) that can otherwise cause the caller-passed
        # `directory` to diverge from the already-validated provider base.
        ensure_root = getattr(self._db, "ensure_indexed_root_identity", None)
        if callable(ensure_root):
            requested_root = self._db_base_directory(directory)
            ensure_root(
                requested_root=requested_root,
                allow_claim_if_missing=True,
            )
            self._root_identity_validated = True

        try:
            import time as _t

            scan_started_at = _t.monotonic()
            _t0 = _t.perf_counter()

            discovery_task: TaskID | None = None
            if self.progress:
                discovery_task = self.progress.add_task(
                    "  └─ Discovering files", total=None, speed="", info=""
                )

            _diff_task: TaskID | None = None
            if self.progress:
                _diff_task = self.progress.add_task(
                    "  └─ Checking for changes",
                    total=1,
                    speed="",
                    info="",
                    start=False,
                )

            # Phase 1: Discovery - Discover files in directory (now parallelized)
            realtime_files: set[Path] = set()
            self._files_seen_during_discovery = realtime_files
            try:
                files = await self._discover_files(
                    directory,
                    patterns,
                    exclude_patterns,
                    discovery_task_id=discovery_task,
                )
            finally:
                self._files_seen_during_discovery = None
            if realtime_files:
                # Realtime can add or remove files after discovery lists them.
                def _reconcile_realtime_files() -> DiscoveryResult:
                    root = directory.resolve()
                    regular: dict[Path, Path] = {}
                    gone: set[Path] = set()
                    for path in realtime_files:
                        try:
                            resolved = path.resolve()
                            if path.is_file():
                                regular[path] = resolved
                            else:
                                gone.add(resolved)
                        except (OSError, RuntimeError):
                            continue

                    reconciled = []
                    seen = set()
                    for path in files:
                        try:
                            resolved = path.resolve()
                        except (OSError, RuntimeError):
                            reconciled.append(path)
                            continue
                        if resolved not in gone:
                            reconciled.append(path)
                            seen.add(resolved)

                    normalized_patterns = self._normalize_discovery_patterns(
                        patterns or []
                    )
                    for path in self._filter_unsupported_extensions(
                        sorted(regular), normalized_patterns
                    ):
                        resolved = regular[path]
                        if resolved not in seen and resolved.is_relative_to(root):
                            reconciled.append(path)
                            seen.add(resolved)
                    return DiscoveryResult(reconciled, incomplete=files.incomplete)

                files = await asyncio.to_thread(_reconcile_realtime_files)
            self.index_gaps.record_scan_discovery(files.incomplete, scan_started_at)
            _t1 = _t.perf_counter()
            if discovery_task is not None and self.progress:
                self.progress.update(
                    discovery_task,
                    total=len(files),
                    completed=len(files),
                    info=f"{len(files)} files",
                )
            logger.info(
                f"Discovery: {len(files)} files in {(_t1 - _t0) * 1000:.0f}ms "
                f"(backend={getattr(self, '_resolved_discovery_backend', 'n/a')})"
            )

            # Phase 2: decide whether orphan cleanup runs at all. The actual
            # row removal is Rust's diff (scoped by cleanup_scope); Python only
            # reads the cleanup flag here, before the handoff, so a
            # cleanup-disabled run never hands the DB over for deletion.
            cleaned_files = 0
            do_cleanup = True
            if self.config and getattr(self.config, "indexing", None) is not None:
                do_cleanup = bool(getattr(self.config.indexing, "cleanup", True))
            if not do_cleanup:
                logger.debug("Skipping orphaned file cleanup (cleanup disabled)")
            elif files.incomplete:
                # Fail closed: discovery tolerated a walk error (an unreadable
                # subtree), so the file list is not trustworthy enough to treat
                # every missing DB row as deleted.
                logger.warning(
                    "Discovery was incomplete (walk errors); skipping orphan "
                    "cleanup for this run to avoid deleting rows for files "
                    "that could not be read"
                )
                do_cleanup = False
            # else: the Rust pipeline owns orphan cleanup via its own diff

            base_directory = self._db_base_directory(self._base_directory)
            cleanup_scope = cleanup_scope_for(directory, base_directory)
            if not files and not files.incomplete:
                do_cleanup = await warn_on_empty_discovery(
                    self._db, directory, base_directory, cleanup_scope, do_cleanup
                )

            logger.debug(
                f"Directory consistency: {len(files)} files discovered; "
                f"orphan cleanup {'enabled' if do_cleanup else 'disabled'}"
            )

            # Phase 2.5: Change detection (skip unchanged files unless force_reindex).
            force_reindex = False
            try:
                if self.config and getattr(self.config, "indexing", None):
                    force_reindex = bool(
                        getattr(self.config.indexing, "force_reindex", False)
                    )
            except Exception:
                force_reindex = False

            files_to_process: list[tuple[Path, str | None]] = [(p, None) for p in files]
            skipped_unchanged = 0

            # Phase 2.6: decide on Python's own connection whether
            # the Rust run has anything to write, BEFORE the database is handed
            # to Rust -- the handoff refuses every reader until Rust returns.
            # See chunkhound/services/rust_incremental_precheck.py.
            rust_plan: RustRunPlan | None = None
            rust_do_cleanup = do_cleanup
            if not force_reindex:
                from chunkhound.pipeline_bridge import rust_mtime_epsilon

                rust_plan = await plan_rust_run(
                    self._db,
                    files,
                    base_directory,
                    rust_mtime_epsilon(self.config),
                    do_cleanup=do_cleanup,
                    files_to_process=files_to_process,
                    cleanup_scope=cleanup_scope,
                )
                files_to_process = _normalize_to_path_tuples(rust_plan.files_to_process)
                rust_do_cleanup = rust_plan.do_cleanup
            skip_rust = rust_plan is not None and rust_plan.skip

            # Phase 3: Parse + Store
            parse_task: TaskID | None = None
            store_task: TaskID | None = None
            if self.progress and not skip_rust:
                # For the Rust pipeline, `files_to_process` is the full
                # discovered-file list (line 1453) — Rust's own diff phase
                # narrows it down internally, and the first "parse" callback
                # below resets this bar's total to the real changed-file
                # count. Seeding it with the full count here would show a
                # misleadingly large total (e.g. "0/65000") until that reset
                # fires. Start with a placeholder instead, matching the other
                # Rust-phase bars (diff/embed/etc.) below, which all defer
                # their real total to a reset() once Rust reports it.
                parse_task = self.progress.add_task(
                    "  └─ Parsing files",
                    total=1,
                    speed="",
                    info="",
                    start=False,
                )
                store_task = self.progress.add_task(
                    "  └─ Handling files",
                    total=len(files_to_process),
                    speed="",
                    info="",
                )

            # Aggregators for streamed storage
            agg_total_files = 0
            agg_total_chunks = 0
            agg_embeddings = 0
            agg_errors: list[dict[str, Any]] = []
            agg_skipped = 0
            agg_skipped_timeout: list[str] = []
            agg_skipped_paths: list[tuple[str, str]] = []
            _diff_elapsed = 0.0
            _cleanup_secs = 0.0

            # Compaction outcome for this run. Python's own compaction happens
            # later, at the DirectoryIndexingService batch-compaction boundary
            # via run_batch_compaction_boundary(), which writes directly onto
            # IndexingStats instead of through this return dict. Only populated
            # when a progress instance is attached, since only the
            # progress-callback phases below observe which branch
            # (write-compact vs write-index) Rust took.
            _compact_ran = False
            _compact_size_before: int | None = None
            _compact_size_after: int | None = None
            _compact_reduction_pct: float | None = None

            # Pre-check the disk usage limit before the Rust pipeline starts.
            _pre_disk_error = self._check_disk_usage_limit()
            if _pre_disk_error:
                with suppress(Exception):
                    record_compaction = getattr(
                        self._db, "record_compaction_outcome", None
                    )
                    if callable(record_compaction):
                        record_compaction("skipped", "rust", reason=_pre_disk_error)
                return {
                    "status": "disk_limit_exceeded",
                    "current_size_mb": _pre_disk_error.current_size_mb,
                    "limit_mb": _pre_disk_error.limit_mb,
                    "error": str(_pre_disk_error),
                    "pipeline": "rust",
                }

            # Skip coordinator-side compaction for this call's Rust run —
            # the Rust pipeline runs its own compaction via
            # DbBackend::run_compaction() internally. Set unconditionally
            # since `self` is a cached/reused coordinator: without a reset
            # here, a later call on the same instance would inherit a stale
            # `True` and skip compaction forever.
            self._skip_compaction = True

            # ── Bulk-index path ─────────────────
            # Detected at top of process_directory to gate cleanup + change detection.
            if skip_rust:
                # Nothing to write or remove: the database is never handed to
                # Rust, so readers are never refused. Rust's store-thread open()
                # would also have recreated HNSW indexes a crashed earlier run
                # left missing -- keep that recovery here (idempotent).
                await self._db.ensure_all_hnsw_indexes_async()
                if _diff_task is not None and self.progress:
                    checked = max(len(files), 1)
                    self.progress.reset(_diff_task, total=checked, start=True)
                    self.progress.update(
                        _diff_task, completed=checked, info="no changes"
                    )
                skipped_unchanged = len(files)
                logger.info(
                    f"Diff: 0/{len(files)} changed "
                    f"({rust_plan.work.skipped_by_hash if rust_plan else 0} "
                    "unchanged-by-hash, "
                    f"{rust_plan.work.mtimes_refreshed if rust_plan else 0} "
                    "mtimes refreshed); Rust pipeline not started"
                )

            else:
                # The Rust pipeline handles parse → embed → write in one call.
                from chunkhound.services.rust_pipeline_runner import (
                    run_rust_indexing_phase,
                )

                # Hide the coordinator's store_task ("Handling files") —
                # the Rust write sub-phase bars (built inside
                # run_rust_indexing_phase) render fine-grained progress
                # themselves. Keep parse_task for the parse phase.
                if self.progress and store_task is not None:
                    self.progress.remove_task(store_task)
                    store_task = None

                rust_result = await run_rust_indexing_phase(
                    db=self._db,
                    config=self.config,
                    embedding_provider=self._embedding_provider,
                    progress=self.progress,
                    files_to_process=_normalize_to_path_tuples(files_to_process),
                    project_root=base_directory,
                    cleanup_scope=cleanup_scope,
                    force_reindex=force_reindex,
                    do_cleanup=rust_do_cleanup,
                    diff_task=_diff_task,
                    parse_task=parse_task,
                )

                _diff_elapsed = rust_result.diff_elapsed
                _compact_ran = rust_result.compact_ran
                _compact_size_before = rust_result.compact_size_before
                _compact_size_after = rust_result.compact_size_after
                _compact_reduction_pct = rust_result.compact_reduction_pct
                # Orphan cleanup is Rust-owned; take its real count/duration
                # from the report instead of leaving the profile at 0.
                cleaned_files = rust_result.files_removed
                _cleanup_secs = rust_result.cleanup_secs

                agg_total_files = rust_result.total_files
                agg_total_chunks = rust_result.total_chunks
                agg_embeddings = rust_result.embeddings_generated
                # Per-file parse timeouts arrive inside rust_result.errors as
                # "parse timed out after {N}s" (chunkhound/pipeline_bridge.py's
                # _parse_with_timeout, surfaced via _split_rust_error). Split
                # those out into the skipped-due-to-timeout bucket, matching
                # realtime process_file's handling,
                # so run.py's timeout-exclusion prompt fires for the Rust path
                # too. _split_rust_error() has already stripped the "{path}: "
                # prefix, so err["error"] is exactly _parse_with_timeout's
                # returned message with nothing else concatenated onto it —
                # anchor on startswith(), not a bare "in" substring search:
                # rust_result.errors also carries embed errors shaped like
                # "embedding failed for N chunk(s): {message}", and a bare
                # substring search would silently reclassify a genuine parse
                # or provider error as a harmless skip if {message} happened
                # to *contain* this phrase anywhere in its free-text body.
                # startswith() only matches when the message itself IS the
                # timeout message, not merely mentions it.
                #
                # Non-timeout skip reasons (binary/unknown/large config) arrive
                # on rust_result.skipped_paths, not in errors.
                agg_errors = []
                agg_skipped_timeout = []
                from chunkhound.pipeline_bridge import PARSE_TIMEOUT_ERROR_PREFIX

                for err in rust_result.errors:
                    if (err.get("error") or "").startswith(PARSE_TIMEOUT_ERROR_PREFIX):
                        agg_skipped_timeout.append(str(err.get("file")))
                    else:
                        agg_errors.append(err)
                agg_skipped_paths = [
                    (str(path), str(reason))
                    for path, reason in rust_result.skipped_paths
                ]
                agg_skipped = len(agg_skipped_timeout) + len(agg_skipped_paths)

                logger.info(
                    f"Diff: {agg_total_files}/{len(files)} changed in "
                    f"{_diff_elapsed * 1000:.0f}ms "
                    f"({rust_result.files_skipped_unchanged} unchanged-by-hash, "
                    f"{rust_plan.work.mtimes_refreshed if rust_plan else 0} "
                    "mtimes refreshed)"
                )
                # Total skipped = discovered files minus those actually processed.
                # skipped_by_hash only covers mtime-changed-but-hash-matched files;
                # the majority (mtime-matched) are not counted in any Rust stat.
                skipped_unchanged = len(files) - agg_total_files

            # Record startup profile if enabled (before heavy parse+store dominates totals)
            try:
                # Cleanup is Rust-owned (its Python phase is gone); its own
                # report supplies the real duration/count. Change-scan stays 0
                # rather than dropping the key run.py's --profile-startup prints.
                self._startup_profile = {
                    "discovery_ms": round((_t1 - _t0) * 1000.0, 3),
                    "cleanup_ms": round(_cleanup_secs * 1000.0, 3),
                    "change_scan_ms": 0.0,
                    "files_discovered": len(files),
                    "orphaned_cleaned": cleaned_files,
                    "files_after_change_scan": len(files_to_process),
                    "parallel_used": bool(
                        getattr(self, "_profile_parallel_used", False)
                    ),
                }
            except Exception:
                pass

            # At this point, all parsed results have been stored by the Rust run
            stats: dict[str, Any] = {
                "total_files": agg_total_files,
                "total_chunks": agg_total_chunks,
                "errors": agg_errors,
                "embeddings_generated": agg_embeddings,
            }

            # Track skipped files (including timeouts)
            skipped_total = agg_skipped
            skipped_due_to_timeout = agg_skipped_timeout
            # Split parse-time skips into timeout vs other (filtered/unsupported/config)
            skipped_filtered = max(0, skipped_total - len(skipped_due_to_timeout))

            # Report newly-skipped files so users can add ignore patterns
            if agg_skipped_paths:
                reason_counts: dict[str, int] = {}
                for _, reason in agg_skipped_paths:
                    reason_counts[reason or "unknown"] = (
                        reason_counts.get(reason or "unknown", 0) + 1
                    )
                breakdown = ", ".join(
                    f"{r}: {c}" for r, c in sorted(reason_counts.items())
                )
                logger.info(
                    f"Skipped {len(agg_skipped_paths)} file(s) during parsing ({breakdown}). "
                    f"These are now recorded in the DB and won't be re-scanned unless their content changes. "
                    f"Add paths to .gitignore or set ignore patterns to exclude them permanently."
                )
                for path, reason in agg_skipped_paths:
                    logger.debug(f"Skipped file: {path} (reason: {reason})")

            total_files = stats["total_files"]
            total_chunks = stats["total_chunks"]

            # Log any errors
            for error in stats["errors"]:
                logger.warning(f"Failed to process {error['file']}: {error['error']}")

            # Complete the file processing progress bar
            if store_task is not None and self.progress:
                task = self.progress.tasks[store_task]
                if task.total:
                    self.progress.update(store_task, completed=task.total)

            # Note: Embedding generation is handled separately via generate_missing_embeddings()
            # to provide a unified progress experience

            # Check for disk limit exceeded errors
            for error in agg_errors:
                if isinstance(error, dict) and error.get("disk_limit_exceeded"):
                    return {
                        "status": "disk_limit_exceeded",
                        "current_size_mb": error["current_size_mb"],
                        "limit_mb": error["limit_mb"],
                        "error": error["error"],
                        "pipeline": "rust",
                    }

            return {
                "status": "success",
                "files_processed": total_files,
                "total_chunks": total_chunks,
                "cleanup": {"deleted_files": cleaned_files},
                "embeddings_generated": stats.get("embeddings_generated", 0),
                "errors": len(agg_errors),
                "skipped": skipped_total + skipped_unchanged,
                "skipped_due_to_timeout": skipped_due_to_timeout,
                "skipped_unchanged": skipped_unchanged,
                "skipped_filtered": skipped_filtered,
                "pipeline": "rust",
                "compaction_ran": _compact_ran,
                "compaction_size_before": _compact_size_before,
                "compaction_size_after": _compact_size_after,
                "compaction_reduction_pct": _compact_reduction_pct,
            }

        except Exception as e:
            import traceback

            logger.error(f"Failed to process directory {directory}: {e}")
            logger.error(f"Traceback: {traceback.format_exc()}")

            if isinstance(e, DiskUsageLimitExceededError):
                return {
                    "status": "disk_limit_exceeded",
                    "current_size_mb": e.current_size_mb,
                    "limit_mb": e.limit_mb,
                    "error": str(e),
                    "pipeline": "rust",
                }
            elif isinstance(e, RustPipelineError):
                return {
                    "status": "error",
                    "error": str(e),
                    "pipeline": "rust",
                    "rust_pipeline_error": True,
                    "transient": e.transient,
                }
            else:
                return {
                    "status": "error",
                    "error": str(e),
                    "pipeline": "rust",
                    "transient": self._is_transient_scan_failure(e),
                }

    def _is_transient_scan_failure(self, error: Exception) -> bool:
        """Identify failures a later scan can recover from."""
        if isinstance(
            error,
            (
                BrokenProcessPool,
                DatabaseCompactionInProgressError,
                DatabaseRustPipelineInProgressError,
            ),
        ):
            return True
        # A read that never started may have queued behind compaction.
        # A read that already started timed out on its own.
        return (
            isinstance(error, DatabaseOperationTimeoutError)
            and not error.may_still_complete
            and self._db.is_compaction_in_progress()
        )

    def _extract_file_id(self, file_record: dict[str, Any] | File) -> int | None:
        """Safely extract file ID from either dict or File model."""
        if isinstance(file_record, File):
            return file_record.id
        elif isinstance(file_record, dict) and "id" in file_record:
            return cast(int | None, file_record["id"])
        else:
            return None

    def _compute_hash_with_fallback(self, file_path: Path) -> str | None:
        """Compute file hash with consistent error handling.

        Args:
            file_path: Path to the file to hash

        Returns:
            Hash string on success, None on error
        """
        try:
            return compute_file_hash(file_path)
        except OSError as e:
            rel_path = self._get_relative_path(file_path).as_posix()
            logger.warning(f"Failed to compute hash for {rel_path}: {e}")
            return None

    def _plan_chunk_changes(
        self,
        chunk_dicts: list[dict[str, Any]],
        file_id: int,
        existing_chunks: list[Chunk],
    ) -> tuple[list[int], list[Chunk], list[Chunk]]:
        """Plan which chunks to delete, update in place, or insert.

        Pure Python: it runs on the database thread inside the provider's
        store_file_result operation. Preserve legacy in-place matches before
        splitting chunks that still need to be matched or inserted.
        """
        new_chunks = [
            Chunk.from_dict({**chunk_data, "file_id": file_id})
            for chunk_data in chunk_dicts
        ]
        if not existing_chunks:
            return [], [], self._validate_chunk_sizes(new_chunks)
        chunk_diff = self._chunk_cache.diff_chunks(
            new_chunks, existing_chunks, self._validate_chunk_sizes
        )
        delete_ids = [
            int(chunk.id) for chunk in chunk_diff.deleted if chunk.id is not None
        ]
        return delete_ids, chunk_diff.moved, chunk_diff.added

    async def get_stats(self) -> dict[str, Any]:
        """Get database statistics.

        Returns:
            Dictionary with file, chunk, embedding, and provider counts.
            When the provider is not connected because the Rust pipeline
            currently owns the database file, returns zeroed stats plus
            `"status": "rust_pipeline_active"` so callers can distinguish
            this transient state from a genuinely empty/disconnected database.
        """
        if not self._db.is_connected:
            zeros: dict[str, Any] = {
                "files": 0,
                "chunks": 0,
                "embeddings": 0,
                "providers": 0,
            }
            if self._db.is_rust_pipeline_in_progress():
                zeros["status"] = "rust_pipeline_active"
            return zeros
        return await self._db.get_stats_async()

    def clear_compaction_skip(self) -> None:
        """Force the next compact_database_with_metrics() call to run for real.

        Called after a Python-side retry pass writes new data (e.g. missing
        embeddings) following a Rust run that reported per-file errors —
        Rust's own internal compaction never covered these newly-written rows.
        """
        self._skip_compaction = False

    async def compact_database_with_metrics(self) -> dict[str, Any]:
        """Compact the database file unconditionally and return metrics.

        This is the batch-indexing contract used at fixed phase boundaries.
        Threshold-gated background maintenance belongs in the provider's
        `compact_if_needed*` APIs instead.

        Returns:
            Dict with status, size_before, size_after, reduction_pct.
        """
        if self._skip_compaction:
            return {"status": "skipped", "reason": "Rust pipeline owns compaction"}

        db_path = str(self._db.db_path)
        try:
            size_before = os.path.getsize(db_path)
        except OSError:
            size_before = 0

        try:
            compacted_size = await self._db.compact_database_async()
        except NotImplementedError:
            return {"status": "skipped", "reason": "No compaction support"}
        except Exception as e:
            if not callable(getattr(self._db, "record_compaction_outcome", None)):
                log_if_not_mcp("error", f"Database compaction failed: {e}")
            return {"status": "error", "error": str(e)}

        reduction_pct = (
            ((size_before - compacted_size) / size_before * 100.0)
            if size_before > 0
            else 0.0
        )
        return {
            "status": "success",
            "size_before": size_before,
            "size_after": compacted_size,
            "reduction_pct": reduction_pct,
        }

    async def compact_if_needed(self) -> dict[str, Any]:
        """Compact the database if fragmentation exceeds threshold.

        Thin wrapper around the provider's threshold-gated
        ``compact_if_needed_async()``.  Returns a status dict for the
        caller's progress/logging layer.

        Returns:
            Dict with ``status`` ("success" | "skipped" | "error") and
            ``compacted`` (bool).
        """
        try:
            compacted = await self._db.compact_if_needed_async()
            if compacted:
                return {"status": "success", "compacted": True}
            return {
                "status": "skipped",
                "compacted": False,
                "reason": "below threshold",
            }
        except NotImplementedError:
            return {"status": "skipped", "compacted": False, "reason": "unsupported"}
        except Exception as e:
            if not callable(getattr(self._db, "record_compaction_outcome", None)):
                log_if_not_mcp("error", f"Database compact_if_needed failed: {e}")
            return {"status": "error", "compacted": False, "error": str(e)}

    async def remove_file(self, file_path: str) -> int:
        """Remove a file and all its chunks from the database.

        Args:
            file_path: Path to the file to remove

        Returns:
            Number of chunks removed
        """
        try:
            # Convert path to relative format for database lookup
            file_path_obj = Path(file_path)
            if self._files_seen_during_discovery is not None:
                self._files_seen_during_discovery.add(file_path_obj)
            relative_path = self._get_relative_path(file_path_obj).as_posix()

            # Get file record to get chunk count before deletion
            file_record = await self._db.get_file_by_path_async(relative_path)
            if not file_record:
                return 0

            # Get file ID
            file_id = self._extract_file_id(file_record)
            if file_id is None:
                return 0

            # Count chunks before deletion
            chunks = await self._db.get_chunks_by_file_id_async(file_id)
            chunk_count = len(chunks) if chunks else 0

            # Delete the file completely (this will also delete chunks and embeddings)
            success = await self._db.delete_file_completely_async(relative_path)

            # Clean up the file lock since the file no longer exists
            if success:
                self._cleanup_file_lock(Path(file_path))

            return chunk_count if success else 0

        except Exception as e:
            logger.error(f"Failed to remove file {file_path}: {e}")
            return 0

    @property
    def has_embedding_provider(self) -> bool:
        """Whether this coordinator can generate vectors for indexed files."""
        return self._embedding_provider is not None

    async def generate_missing_embeddings(
        self,
        exclude_patterns: list[str] | None = None,
        metrics_collector: BatchMetricsCollector | None = None,
        admit: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Generate embeddings for chunks that don't have them.

        Args:
            exclude_patterns: Optional file patterns to exclude from embedding generation
            admit: Optional filter over the chunks about to be sent; see
                EmbeddingService.generate_missing_embeddings()

        Returns:
            Dictionary with generation results

        Raises:
            DatabaseTemporarilyUnavailableError: Retry when the database is available.
        """
        if not self._embedding_provider:
            return {
                "status": "error",
                "error": "No embedding provider configured",
                "generated": 0,
            }

        try:
            # Use EmbeddingService for embedding generation
            from .embedding_service import EmbeddingService

            embedding_batch_size = 1000
            max_concurrent_batches = None
            if self.config and self.config.embedding:
                embedding_batch_size = self.config.embedding.batch_size
                max_concurrent_batches = self.config.embedding.max_concurrent_batches

            db_batch_size = 5000
            if self.config and self.config.indexing:
                db_batch_size = self.config.indexing.db_batch_size

            embedding_service = EmbeddingService(
                database_provider=self._db,
                embedding_provider=self._embedding_provider,
                embedding_batch_size=embedding_batch_size,
                db_batch_size=db_batch_size,
                max_concurrent_batches=max_concurrent_batches,
                progress=self.progress,
                metrics_collector=metrics_collector,
            )

            result = await embedding_service.generate_missing_embeddings(
                exclude_patterns=exclude_patterns, admit=admit
            )
            return result

        except DatabaseTemporarilyUnavailableError:
            raise
        except Exception as e:
            logger.error(
                f"[IndexCoord-Missing] Failed to generate missing embeddings: {e}"
            )
            return {"status": "error", "error": str(e), "generated": 0}

    async def _generate_embeddings(
        self,
        chunk_ids: list[int],
        chunks: list[dict[str, Any]],
        connection: Any = None,
    ) -> int:
        """Generate embeddings for chunks."""
        if not self._embedding_provider:
            return 0

        # VALIDATION: Ensure chunk IDs and chunks are aligned
        if len(chunk_ids) != len(chunks):
            error_msg = (
                f"Data mismatch in embedding generation: "
                f"{len(chunk_ids)} chunk IDs but {len(chunks)} chunks. "
                f"This indicates a bug in chunk processing."
            )
            logger.error(f"[IndexCoord] {error_msg}")
            raise ValueError(error_msg)

        try:
            # Filter out chunks with empty text content before embedding
            valid_chunk_data = []
            empty_count = 0
            for chunk_id, chunk in zip(chunk_ids, chunks):
                from chunkhound.core.utils import format_chunk_for_embedding
                from chunkhound.utils.normalization import normalize_content

                code = normalize_content(chunk.get("code", ""))
                if code:  # Only include chunks with actual content
                    # Extract constants from metadata if available
                    metadata = chunk.get("metadata") or {}
                    constants = metadata.get("constants")
                    rule_target = metadata.get("rule_target")
                    text = format_chunk_for_embedding(
                        code=code,
                        file_path=chunk.get("file_path"),
                        language=chunk.get("language"),
                        constants=constants,
                        rule_target=rule_target,
                    )
                    valid_chunk_data.append((chunk_id, chunk, text))
                else:
                    empty_count += 1

            # Log metrics for empty chunks
            if empty_count > 0:
                logger.debug(
                    f"Filtered {empty_count} empty text chunks before embedding generation"
                )

            if not valid_chunk_data:
                logger.debug(
                    "No valid chunks with text content for embedding generation"
                )
                return 0

            # Extract data for embedding generation
            valid_chunk_ids = [chunk_id for chunk_id, _, _ in valid_chunk_data]
            texts = [text for _, _, text in valid_chunk_data]

            # Generate embeddings (progress tracking handled by missing embeddings phase)
            limit_error = check_embedding_disk_usage_limit(self._db)
            if limit_error is not None:
                raise limit_error
            embedding_results = await self._embedding_provider.embed_batch(texts)

            # Store embeddings in database
            embeddings_data = []
            for chunk_id, vector in zip(valid_chunk_ids, embedding_results):
                embeddings_data.append(
                    {
                        "chunk_id": chunk_id,
                        "provider": self._embedding_provider.name,
                        "model": self._embedding_provider.model,
                        "dims": len(vector),
                        "embedding": vector,
                    }
                )

            # CRITICAL FIX: Ensure clean transaction state before database insertion
            # In concurrent scenarios, the executor thread may have an aborted transaction
            # from a previous operation. Try insertion, and if we get a transaction error,
            # clean up and retry once.
            try:
                result = self._db.insert_embeddings_batch(
                    embeddings_data, connection=connection
                )
                return result
            except Exception as e:
                if "transaction is aborted" in str(e).lower():
                    logger.warning(
                        "[IndexCoord] Transaction aborted during embedding insertion, "
                        "attempting recovery and retry"
                    )
                    # Try to clean up the aborted transaction
                    try:
                        self._db.rollback_transaction()
                    except Exception:
                        pass  # Ignore errors during cleanup

                    # Retry the insertion with a fresh transaction
                    result = self._db.insert_embeddings_batch(
                        embeddings_data, connection=connection
                    )
                    logger.info(
                        f"[IndexCoord] Successfully inserted {result} embeddings after "
                        f"transaction recovery"
                    )
                    return result
                else:
                    # Not a transaction error, re-raise
                    raise

        except DiskUsageLimitExceededError:
            raise
        except Exception as e:
            # Log chunk details for debugging oversized chunks
            text_sizes = [len(text) for text in texts] if "texts" in locals() else []
            max_chars = max(text_sizes) if text_sizes else 0
            logger.error(
                f"[IndexCoord] Failed to generate embeddings (chunks: {len(text_sizes)}, max_chars: {max_chars}): {e}"
            )
            return 0

    async def _generate_embeddings_batch(
        self, file_chunks: list[tuple[int, dict[str, Any]]]
    ) -> int:
        """Generate embeddings for chunks in optimized batches."""
        if not self._embedding_provider or not file_chunks:
            return 0

        # Extract chunk IDs and text content
        chunk_ids = [chunk_id for chunk_id, _ in file_chunks]
        chunks = [chunk_data for _, chunk_data in file_chunks]

        return await self._generate_embeddings(chunk_ids, chunks)

    async def _discover_files_parallel(
        self,
        directory: Path,
        patterns: list[str],
        exclude_patterns: list[str],
        discovery_task_id: TaskID | None = None,
    ) -> DiscoveryResult | None:
        """Parallel directory discovery using multi-core traversal.

        ARCHITECTURE: Partitions directory tree at top level and processes subtrees
        in parallel using ProcessPoolExecutor. Workers are isolated processes to avoid
        GIL contention and enable true parallelism.

        Args:
            directory: Resolved directory path to search
            patterns: File patterns to include (validated non-empty)
            exclude_patterns: Patterns to exclude

        Returns:
            List of discovered file paths on successful parallel discovery,
            or None to signal fallback to sequential mode is needed

        Raises:
            Logs warnings and returns None on errors
        """
        setup = await asyncio.to_thread(
            self._prepare_parallel_discovery, directory, exclude_patterns
        )
        if setup is None:
            return None
        subtrees, parent_gitignores, effective_excludes, num_workers = setup

        # Now that parallel mode is confirmed, switch the discovery task from
        # an indeterminate spinner to a determinate per-subtree count. The
        # +1 accounts for the root-directory-itself scan below — folded into
        # the same denominator as the bar's total so the info text's count
        # never disagrees with the bar (see the root-scan tick further down).
        _discovery_units = len(subtrees) + 1
        if discovery_task_id is not None and self.progress is not None:
            self.progress.update(
                discovery_task_id,
                total=_discovery_units,
                completed=0,
                info=f"0/{_discovery_units} subtrees",
            )

        # Process subtrees in parallel
        loop = asyncio.get_running_loop()
        pool = ExitStack()
        try:
            executor = pool.enter_context(
                ProcessPoolExecutor(
                    max_workers=num_workers,
                    mp_context=multiprocessing.get_context("spawn"),
                    initializer=exit_when_parent_dies,
                )
            )
            futures = []
            for subtree, engine_args in subtrees:
                fut = loop.run_in_executor(
                    executor,
                    walk_subtree_worker,
                    subtree,
                    directory,
                    patterns,
                    effective_excludes,
                    parent_gitignores,
                    engine_args,
                )
                futures.append(fut)

            # Wait for all subtrees to complete, ticking progress as each one
            # finishes. Completion order doesn't matter here — the
            # aggregation below re-sorts/merges results regardless of the
            # order they arrive in.
            subtree_results = []
            for _fut in asyncio.as_completed(futures):
                subtree_results.append(await _fut)
                if discovery_task_id is not None and self.progress is not None:
                    self.progress.update(
                        discovery_task_id,
                        advance=1,
                        info=f"{len(subtree_results)}/{_discovery_units} subtrees",
                    )
        finally:
            # Waiting for workers (including after a worker failure) can block.
            await asyncio.to_thread(pool.close)

        root_files = await asyncio.to_thread(
            self._scan_parallel_discovery_root,
            directory,
            patterns,
            effective_excludes,
            parent_gitignores,
        )
        if discovery_task_id is not None and self.progress is not None:
            self.progress.update(
                discovery_task_id,
                advance=1,
                info=f"{_discovery_units}/{_discovery_units} subtrees",
            )

        return await asyncio.to_thread(
            self._merge_parallel_discovery_results, subtree_results, root_files
        )

    def _discovery_db_excludes(self, directory: Path) -> tuple[list[str], list[str]]:
        """Return legacy Git rules and literal matcher rules for database artifacts."""
        try:
            db_path = getattr(self._db, "db_path", None)
            if not db_path or is_memory_db_path(db_path):
                return [], []
            resolved = Path(db_path).resolve()
            relative = resolved.relative_to(directory.resolve()).as_posix()
            is_directory = resolved.is_dir()
        except (OSError, RuntimeError, TypeError, ValueError):
            return [], []

        anchored = f"/{relative.translate(_GITIGNORE_LITERAL_ESCAPES)}"
        if is_directory:
            return [relative, f"{relative}/**"], [anchored, f"{anchored}/**"]
        return [relative], [anchored, f"{anchored}.wal", f"{anchored}.root.json"]

    def _combined_discovery_excludes(
        self,
        exclude_patterns: list[str],
        raw_db_excludes: list[str],
        db_excludes: list[str],
        *,
        include_global: bool = False,
    ) -> list[str]:
        """Order rules by precedence without dropping repeated patterns."""
        idx = self._indexing_config_or_none()
        get_effective = getattr(idx, "get_effective_config_excludes", None)
        if callable(get_effective):
            combined = list(get_effective())
        elif idx is not None:
            from chunkhound.core.config.indexing_config import IndexingConfig

            combined = IndexingConfig._default_excludes()
        else:
            combined = []
        if include_global:
            self._extend_with_global_gitignore(combined)

        # Ignore the DB suffix added during preparation when recognizing the
        # config list echoed by CLI and MCP callers.
        caller = exclude_patterns
        if raw_db_excludes and caller[-len(raw_db_excludes) :] == raw_db_excludes:
            caller = caller[: -len(raw_db_excludes)]
        if caller != getattr(idx, "exclude", None):
            combined.extend(caller)
        combined.extend(db_excludes)
        return combined

    def _parallel_discovery_engine_args(
        self, directory: Path, effective_excludes: list[str]
    ) -> dict[str, Any]:
        """Share the matcher inputs between the planner and the walks."""
        idx = self._indexing_config_or_none()
        backend, overlay = self._ignore_backend_and_overlay()
        return {
            "root": directory,
            "sources": idx.resolve_ignore_sources() if idx is not None else ["config"],
            "cfg": effective_excludes,
            "backend": backend,
            "overlay": overlay,
        }

    def _prepare_parallel_discovery(
        self, directory: Path, exclude_patterns: list[str]
    ) -> (
        tuple[list[tuple[Path, dict[str, Any]]], dict[Path, list[str]], list[str], int]
        | None
    ):
        """Select the top-level directories and matcher inputs for workers."""
        raw_db_excludes, db_excludes = self._discovery_db_excludes(directory)
        effective_excludes = self._combined_discovery_excludes(
            exclude_patterns, raw_db_excludes, db_excludes, include_global=True
        )
        engine_args = self._parallel_discovery_engine_args(
            directory, effective_excludes
        )
        engine = self._get_or_build_ignore_engine(**engine_args)
        # A contents-only rule does not match the directory itself. It is safe
        # to skip that directory up front only if nothing can be re-included.
        contents_excludes = (
            set()
            if any(pattern.startswith("!") for pattern in effective_excludes)
            else set(effective_excludes)
        )
        top_level_items = []
        try:
            for item in directory.iterdir():
                try:
                    if not item.is_dir():
                        continue
                except (FileNotFoundError, NotADirectoryError):
                    continue
                if f"**/{item.name}/**" in contents_excludes and not any(
                    char in item.name for char in _GITIGNORE_GLOB_CHARACTERS
                ):
                    continue
                if engine is not None and engine.matches(item, is_dir=True):
                    continue
                top_level_items.append(item)
        except (PermissionError, OSError) as e:
            logger.warning(f"Error accessing directory {directory}: {e}")
            return None

        # Check if parallel mode is beneficial
        # Use config value if available, otherwise use default of 4
        min_dirs_threshold = (
            self.config.indexing.min_dirs_for_parallel if self.config else 4
        )
        if len(top_level_items) < min_dirs_threshold:
            logger.info(
                f"Using sequential discovery: {len(top_level_items)} top-level dirs "
                f"< {min_dirs_threshold} threshold (parallel overhead not worthwhile)"
            )
            return None

        # CRITICAL: Pre-load root .gitignore before spawning workers
        # Workers need parent patterns to correctly apply gitignore inheritance
        parent_gitignores: dict[Path, list[str]] = {}
        parent_gitignores[directory] = load_gitignore_patterns(directory, directory)

        # Pre-compute repo roots once in the main process to avoid re-scanning
        # the entire tree in each worker when building repo-aware engines.
        try:
            precomputed_roots = self._get_or_detect_repo_roots(
                directory,
                effective_excludes,
                prune_ignored_gitfile_roots="gitignore" in engine_args["sources"],
                workspace_root_only_gitignore=engine_args["overlay"],
            )
        except Exception as e:
            logger.debug(
                "Failed to precompute repo roots for parallel discovery: {}", e
            )
            precomputed_roots = []

        # Determine number of workers for directory discovery
        # Scale based on number of subtrees and available cores
        # Use config value if available, otherwise use default of 16
        max_workers = self.config.indexing.max_discovery_workers if self.config else 16
        num_workers = min(
            os.cpu_count() or DEFAULT_CPU_COUNT, len(top_level_items), max_workers
        )

        logger.info(
            f"Using parallel discovery: {len(top_level_items)} top-level dirs, "
            f"{num_workers} workers (max: {max_workers})"
        )

        subtrees: list[tuple[Path, dict[str, Any]]] = []
        for subtree in top_level_items:
            # Filter precomputed repo roots to those under this subtree
            roots_for_subtree = []
            try:
                sres = subtree.resolve()
                for rr in precomputed_roots:
                    try:
                        if rr.resolve().is_relative_to(sres):
                            roots_for_subtree.append(rr)
                    except Exception:
                        # Fallback for Python versions without is_relative_to or resolution issues
                        try:
                            rr.resolve().relative_to(sres)
                            roots_for_subtree.append(rr)
                        except Exception:
                            pass
            except Exception:
                roots_for_subtree = precomputed_roots

            subtrees.append(
                (
                    subtree,
                    {
                        "mode": "repo_aware",
                        "root": engine_args["root"],
                        "sources": engine_args["sources"],
                        "cfg": effective_excludes,
                        "roots": roots_for_subtree,
                        "backend": engine_args["backend"],
                        "workspace_nonrepo_overlay": engine_args["overlay"],
                    },
                )
            )
        return subtrees, parent_gitignores, effective_excludes, num_workers

    def _scan_parallel_discovery_root(
        self,
        directory: Path,
        patterns: list[str],
        effective_excludes: list[str],
        parent_gitignores: dict[Path, list[str]],
    ) -> DiscoveryResult:
        """Scan root-level files using the planner's matcher inputs."""
        local_engine = self._get_or_build_ignore_engine(
            **self._parallel_discovery_engine_args(directory, effective_excludes)
        )

        # Enumerate the root directory's own files (not its subdirectories --
        # those went to the workers above). This goes through the same native
        # scan as any other walk, capped at depth 1: listing the directory in
        # Python re-ran the include filter with Python fnmatch, which disagreed
        # with the walker's for directory-anchored patterns (`src/**/*.py`
        # dropped a root-level `x.py` while keeping `docs/y.py`). One scanner,
        # one answer, whatever a file's depth.
        root_error_sink: list[int] = []
        root_files, _ = walk_directory_tree(
            directory,
            directory,
            patterns,
            effective_excludes,
            parent_gitignores,
            ignore_engine=local_engine,
            max_depth=1,
            error_sink=root_error_sink,
        )
        return DiscoveryResult(
            root_files, incomplete=bool(root_error_sink and root_error_sink[0] > 0)
        )

    @staticmethod
    def _merge_parallel_discovery_results(
        subtree_results: list[tuple[list[Path], list[str]]], root_files: DiscoveryResult
    ) -> DiscoveryResult:
        # Merge sorted worker results efficiently using heap-based merge
        # Workers already sort their results, so we merge k sorted lists
        import heapq

        # Collect sorted file lists and errors from workers
        sorted_worker_results = []
        all_errors = []
        for files, errors in subtree_results:
            if files:  # Only include non-empty results
                sorted_worker_results.append(sorted(files))
            all_errors.extend(errors)
        if all_errors:
            logger.error(
                f"Parallel discovery encountered {len(all_errors)} worker errors:"
            )
            for error in all_errors[:5]:  # Log first 5 errors
                logger.error(f"  - {error}")
            if len(all_errors) > 5:
                logger.error(f"  ... and {len(all_errors) - 5} more errors")
        # A partial root or worker listing must not authorize orphan cleanup.
        incomplete = root_files.incomplete or bool(all_errors)

        # Add root files as a sorted list
        if root_files:
            sorted_worker_results.append(sorted(root_files))

        # Merge sorted results: O(n log k) where k is number of workers
        # More efficient than concatenating and sorting: O(n log n)
        if sorted_worker_results:
            all_files = list(heapq.merge(*sorted_worker_results, key=str))
        else:
            all_files = []

        logger.info(f"Parallel discovery complete: found {len(all_files)} files")
        return DiscoveryResult(all_files, incomplete=incomplete)

    async def _discover_files(
        self,
        directory: Path,
        patterns: list[str] | None,
        exclude_patterns: list[str] | None,
        parallel_discovery: bool | None = None,
        discovery_task_id: TaskID | None = None,
    ) -> DiscoveryResult:
        """Discover files in directory matching patterns with efficient exclude filtering.

        PERFORMANCE: Automatically selects parallel vs sequential discovery based on:
        - Config setting (parallel_discovery)
        - Directory structure size (min_dirs_for_parallel threshold)
        - Falls back to sequential on any parallel errors

        Args:
            directory: Directory to search
            patterns: File patterns to include (REQUIRED - must be provided by configuration layer)
            exclude_patterns: File patterns to exclude (optional - will load from config if None)
            parallel_discovery: Enable parallel directory traversal (default: from config)
                - Activates when >= min_dirs_for_parallel top-level directories exist
                - Scales workers based on number of subdirectories (max: max_discovery_workers)
                - Falls back to sequential for small directory structures

        Raises:
            ValueError: If patterns is None/empty (configuration layer error)
        """

        # Validate inputs - fail fast on configuration errors
        if not patterns:
            raise ValueError(
                "patterns parameter is required for directory discovery. "
                "Configuration layer must provide file patterns."
            )

        self._repo_roots_cache = {}
        cache = self._repo_roots_cache
        # A cancelled worker can still enter another probe after a new scan starts.
        token = _active_repo_roots_cache.set(cache)
        try:
            result = await self._discover_files_for_run(
                directory,
                patterns,
                exclude_patterns,
                parallel_discovery,
                discovery_task_id,
            )
        finally:
            _active_repo_roots_cache.reset(token)
        return await self._finish_repo_root_detection(cache, result)

    async def _discover_files_for_run(
        self,
        directory: Path,
        patterns: list[str],
        exclude_patterns: list[str] | None,
        parallel_discovery: bool | None,
        discovery_task_id: TaskID | None,
    ) -> DiscoveryResult:
        """List files with the selected backend and preserve native fallbacks."""
        # Preparation appends the DB rules; keep the caller's list unchanged.
        discovery_excludes = list(exclude_patterns or [])

        # Use default (enabled) if not explicitly specified
        if parallel_discovery is None:
            parallel_discovery = True  # Default: parallel discovery enabled

        (
            directory,
            normalized_patterns,
            engine_args,
            git_files,
        ) = await asyncio.to_thread(
            self._prepare_discovery, directory, patterns, discovery_excludes
        )
        if git_files is not None and not git_files.needs_walk:
            return git_files

        def _filter_walk_result(
            walked: DiscoveryResult, *, sort: bool = False
        ) -> DiscoveryResult:
            """Keep additions without replacing any path from the fallback."""
            if git_files is not None:
                walked = DiscoveryResult(
                    sorted(set(walked).union(git_files)),
                    incomplete=walked.incomplete or git_files.incomplete,
                )
            return self._filter_discovery_result(walked, normalized_patterns, sort=sort)

        # Try parallel discovery if enabled
        if parallel_discovery:
            try:
                discovered_files = await self._discover_files_parallel(
                    directory,
                    normalized_patterns,
                    discovery_excludes,
                    discovery_task_id=discovery_task_id,
                )
                # Check if parallel succeeded (returns files) or signaled fallback (returns None)
                if discovered_files is not None:
                    # Parallel discovery returns pre-sorted results (via heapq.merge)
                    try:
                        # mark for startup profile that parallel was used
                        setattr(self, "_profile_parallel_used", True)
                    except Exception:
                        pass
                    return await asyncio.to_thread(
                        _filter_walk_result, discovered_files
                    )
                # Otherwise fall through to sequential (None signal)
            except Exception as e:
                # Preserve full error context for debugging large repo issues
                import traceback

                error_traceback = traceback.format_exc()
                logger.warning(
                    f"Parallel discovery failed for {directory}, falling back to sequential:\n"
                    f"  Error: {type(e).__name__}: {e}\n"
                    f"  Traceback (last 3 frames):\n"
                    f"{''.join(traceback.format_tb(e.__traceback__)[-3:])}"
                )
                logger.debug(f"Full traceback:\n{error_traceback}")
                # Fall through to sequential

        def _discover_sequential() -> DiscoveryResult:
            ignore_engine_obj = self._build_sequential_discovery_engine(engine_args)
            logger.debug("Falling through to sequential walker")
            discovered_files = self._walk_directory_with_excludes(
                directory,
                normalized_patterns,
                engine_args["cfg"] if engine_args is not None else discovery_excludes,
                ignore_engine_obj,
                engine_args,
            )
            logger.debug(f"Sequential walker found {len(discovered_files)} files")
            try:
                setattr(self, "_profile_parallel_used", False)
            except Exception:
                pass
            return _filter_walk_result(discovered_files, sort=True)

        return await asyncio.to_thread(_discover_sequential)

    def _prepare_discovery(
        self, directory: Path, patterns: list[str], exclude_patterns: list[str]
    ) -> tuple[Path, list[str], dict[str, Any] | None, DiscoveryResult | None]:
        """Prepare traversal and return the filtered Git listing if it suffices."""
        # Prepare ignore engine parameters (defer heavy engine build unless sequential path is taken)
        engine_args: dict[str, Any] | None = None
        indexing_config = self._indexing_config_or_none()
        if indexing_config is not None:
            # Resolve ignore sources/config with backward-compatible fallbacks
            _idx = indexing_config
            if _idx is not None and callable(
                getattr(_idx, "resolve_ignore_sources", None)
            ):
                sources = _idx.resolve_ignore_sources()
            else:
                # Default to gitignore-only semantics when unspecified
                sources = ["gitignore"]
            raw_db_excludes, db_excludes = self._discovery_db_excludes(directory)
            exclude_patterns.extend(raw_db_excludes)
            cfg_excludes = self._combined_discovery_excludes(
                exclude_patterns, raw_db_excludes, db_excludes
            )
            backend, workspace_root_only_gitignore = self._ignore_backend_and_overlay()
            engine_args = {
                "mode": "repo_aware",
                "root": directory.resolve(),
                "sources": sources,
                "cfg": cfg_excludes,
                "backend": backend,
                "workspace_nonrepo_overlay": workspace_root_only_gitignore,
            }
            # Provide precomputed repo roots to parallel workers so they can
            # avoid re-detecting per process
            try:
                roots = self._get_or_detect_repo_roots(
                    directory.resolve(),
                    cfg_excludes,
                    prune_ignored_gitfile_roots="gitignore" in (sources or []),
                    workspace_root_only_gitignore=workspace_root_only_gitignore,
                )
                if roots:
                    engine_args["roots"] = roots
            except Exception:
                pass

        # Resolve directory once for consistent path handling
        directory = directory.resolve()

        patterns = self._normalize_discovery_patterns(patterns)

        # If configured, try Git-backed discovery first (fast path)
        try:
            indexing_config = self._indexing_config_or_none()
            _disc_backend = (
                getattr(indexing_config, "discovery_backend", "auto")
                if indexing_config is not None
                else "auto"
            )
        except Exception:
            _disc_backend = "auto"

        # Resolve 'auto' to a concrete backend using a fast heuristic
        def _decide_backend() -> tuple[str, list[str]]:
            reasons: list[str] = []
            indexing_config = self._indexing_config_or_none()
            try:
                eff = (
                    indexing_config.get_effective_config_excludes()
                    if indexing_config is not None
                    else []
                )
                if indexing_config is not None and callable(
                    getattr(indexing_config, "resolve_ignore_sources", None)
                ):
                    sources = indexing_config.resolve_ignore_sources()
                else:
                    sources = ["gitignore"]
                workspace_root_only_gitignore = (
                    bool(getattr(indexing_config, "workspace_gitignore_nonrepo", False))
                    if indexing_config is not None
                    else False
                )
                backend, _ = self._ignore_backend_and_overlay()
                prune_gitignored = self._prune_gitignored_repo_roots(sources, backend)
                repo_roots = self._get_or_detect_repo_roots(
                    directory,
                    eff,
                    prune_ignored_gitfile_roots=prune_gitignored,
                    workspace_root_only_gitignore=workspace_root_only_gitignore,
                )
                if (
                    repo_roots
                    and directory not in repo_roots
                    and not prune_gitignored
                    and "gitignore" in sources
                ):
                    # Additional boundaries must not switch a mixed workspace
                    # to Git-only and drop files the native walk used to find.
                    repo_roots = self._get_or_detect_repo_roots(
                        directory,
                        eff,
                        prune_ignored_gitfile_roots=True,
                        workspace_root_only_gitignore=workspace_root_only_gitignore,
                    )
                    if not repo_roots:
                        return "git", ["additional_repos"]
                if not repo_roots:
                    probe = self._configured_negation_probe(patterns)
                    if probe and self._get_or_detect_repo_roots(
                        directory,
                        eff,
                        prune_ignored_gitfile_roots=prune_gitignored,
                        workspace_root_only_gitignore=workspace_root_only_gitignore,
                        **probe,
                    ):
                        return "git", ["config_reincluded_repos"]
            except Exception:
                repo_roots = []
            if not repo_roots:
                reasons.append("no_repos")
                return "python", reasons
            # Count non-repo top-level entries (dirs/files) that are not excluded
            non_repo_items = 0
            try:
                for item in directory.iterdir():
                    try:
                        if any(
                            item.resolve().is_relative_to(rr.resolve())
                            for rr in repo_roots
                        ):
                            continue
                    except Exception:
                        try:
                            _ = [
                                item.resolve().relative_to(rr.resolve())
                                for rr in repo_roots
                            ]
                            # if any succeeded, it's in a repo
                            inside = False
                            for rr in repo_roots:
                                try:
                                    item.resolve().relative_to(rr.resolve())
                                    inside = True
                                    break
                                except Exception:
                                    pass
                            if inside:
                                continue
                        except Exception:
                            pass
                    non_repo_items += 1
                    if non_repo_items > 1:
                        break
            except Exception:
                pass
            if non_repo_items == 0:
                reasons.append("all_repos")
                return "git_only", reasons
            reasons.append("mixed")
            return "git", reasons

        if _disc_backend == "auto":
            _resolved, _reasons = _decide_backend()
        else:
            _resolved, _reasons = _disc_backend, ["explicit"]

        # Expose resolved backend for diagnostics/profiling
        try:
            setattr(self, "_resolved_discovery_backend", _resolved)
            setattr(self, "_resolved_discovery_reasons", _reasons)
        except Exception:
            pass

        logger.debug(f"Discovery backend resolved: {_resolved} (reasons: {_reasons})")

        use_git_backend = _resolved in ("git", "git_only")
        git_only_mode = _resolved == "git_only"

        if use_git_backend:
            files_git = self._discover_files_via_git(
                directory,
                patterns,
                exclude_patterns,
                fallback_to_python=(not git_only_mode),
            )
            logger.debug(
                f"Git discovery returned: {len(files_git) if files_git is not None else 'None'} files"
            )
            # If Git enumeration succeeded (not None), return the result.
            # An empty list means git ran but no files matched after
            # include/exclude filtering — that is a legitimate result.
            # None means git was unavailable or no repos found; fall through
            # to parallel/sequential discovery. A result can also request that
            # walk if the Git listing would have been empty before re-includes.
            if files_git is not None:
                try:
                    setattr(self, "_profile_parallel_used", False)
                except Exception:
                    pass
                filtered = self._filter_discovery_result(files_git, patterns, sort=True)
                return directory, patterns, engine_args, filtered

        return directory, patterns, engine_args, None

    def _build_sequential_discovery_engine(
        self, engine_args: dict[str, Any] | None
    ) -> _IgnoreMatcher | None:
        # Build the ignore engine only now (avoid heavy pre-build when parallel succeeds)
        if engine_args is not None:
            try:
                return self._get_or_build_ignore_engine(
                    root=engine_args["root"],
                    sources=engine_args["sources"],
                    cfg=engine_args["cfg"],
                    backend=engine_args.get("backend", "python"),
                    overlay=engine_args.get("workspace_nonrepo_overlay", False),
                )
            except Exception:
                pass
        return None

    @staticmethod
    def _normalize_discovery_patterns(patterns: list[str]) -> list[str]:
        try:
            from chunkhound.utils.file_patterns import normalize_include_patterns

            return normalize_include_patterns(list(patterns)) if patterns else patterns
        except Exception:
            return patterns

    def _filter_discovery_result(
        self, files: DiscoveryResult, patterns: list[str], *, sort: bool = False
    ) -> DiscoveryResult:
        return DiscoveryResult(
            self._filter_unsupported_extensions(
                sorted(files) if sort else files, patterns
            ),
            incomplete=getattr(files, "incomplete", False),
            needs_walk=getattr(files, "needs_walk", False),
        )

    def _filter_unsupported_extensions(
        self, files: list[Path], patterns: list[str]
    ) -> list[Path]:
        """Drop files with no language support that only matched via a
        complex/wildcard include pattern. See passes_extension_filter() in
        file_patterns.py for the shared predicate.
        """
        idx_cfg = self._indexing_config_or_none()
        index_unknown = bool(
            idx_cfg is not None and getattr(idx_cfg, "index_unknown_files", False)
        )
        # Summarize once for the whole batch; per-file re-summarization would be
        # O(patterns) work on every discovered file.
        prepared = prepare_extension_filter(patterns)
        return [
            f
            for f in files
            if passes_extension_filter(f, patterns, index_unknown, prepared=prepared)
        ]

    def _discover_files_via_git(
        self,
        directory: Path,
        patterns: list[str] | None,
        exclude_patterns: list[str] | None,
        fallback_to_python: bool = True,
    ) -> DiscoveryResult | None:
        """Enumerate files using `git ls-files` per repo when available.

        Falls back (returns None) when Git is missing, errors occur, or no repos are found.
        Always applies ChunkHound include patterns and config/default excludes on top
        of Git results. Non-repo portions of the directory are scanned using the
        Python walker while pruning repo subtrees. The returned
        ``DiscoveryResult.incomplete`` is True when a listing, native ignore
        check or non-repo walk failed (the listing is then partial).
        """
        incomplete = False

        try:
            # Quick probe: ensure git exists
            import shutil as _sh

            if _sh.which("git") is None:
                return None
        except Exception:
            return None

        try:
            from chunkhound.utils.file_patterns import (
                load_gitignore_patterns as _load_gi,
            )
            from chunkhound.utils.file_patterns import (
                walk_directory_tree as _walk,
            )
            from chunkhound.utils.git_discovery import GitIgnoreAdmission
            from chunkhound.utils.git_discovery import (
                list_repo_files_via_git as _git_list,
            )
        except Exception:
            return None

        patterns = list(patterns or [])
        exclude_patterns_local = list(exclude_patterns or [])

        # Effective config excludes (includes defaults even with sentinel)
        try:
            _idx = getattr(self, "config", None)
            _idx = getattr(_idx, "indexing", None)
            if _idx is not None and callable(
                getattr(_idx, "get_effective_config_excludes", None)
            ):
                config_excludes = list(_idx.get_effective_config_excludes())
            else:
                from chunkhound.core.config.indexing_config import (
                    IndexingConfig as _Idx,
                )

                config_excludes = _Idx._default_excludes()
        except Exception:
            from chunkhound.core.config.indexing_config import IndexingConfig as _Idx

            config_excludes = _Idx._default_excludes()

        global_excludes: list[str] = []
        self._extend_with_global_gitignore(global_excludes)
        # Also exclude dynamic DB path when it lives under directory.
        raw_db_excludes, _ = self._discovery_db_excludes(directory)
        effective_excludes = [*config_excludes, *global_excludes, *raw_db_excludes]

        backend, workspace_root_only_gitignore = self._ignore_backend_and_overlay()
        sources: list[str] = []
        legacy_prune_gitignored = False
        prune_gitfile_roots = False
        try:
            idx = getattr(getattr(self, "config", None), "indexing", None)
            sources = idx.resolve_ignore_sources() if idx is not None else []
            prune_gitfile_roots = self._prune_gitignored_repo_roots(sources, backend)
            legacy_prune_gitignored = "gitignore" in (sources or [])
            workspace_root_only_gitignore = bool(
                getattr(idx, "workspace_gitignore_nonrepo", False)
            )
        except Exception:
            prune_gitfile_roots = False
            workspace_root_only_gitignore = False

        config_negations = tuple(p for p in config_excludes if p.startswith("!"))
        legacy_roots: list[Path] = []
        git_roots: list[Path] = []
        reinclude_roots: list[Path] = []
        try:
            # Keep the old boundaries for deciding what the native walk covered.
            legacy_roots = self._get_or_detect_repo_roots(
                directory,
                effective_excludes,
                prune_ignored_gitfile_roots=legacy_prune_gitignored,
                workspace_root_only_gitignore=workspace_root_only_gitignore,
            )
            git_roots = legacy_roots
            heavy_dirs = tuple(_heavy_dirs_to_skip(patterns))
            if legacy_prune_gitignored != prune_gitfile_roots:
                git_roots = self._get_or_detect_repo_roots(
                    directory,
                    effective_excludes,
                    prune_ignored_gitfile_roots=prune_gitfile_roots,
                    workspace_root_only_gitignore=workspace_root_only_gitignore,
                    heavy_dirs=heavy_dirs,
                )
            if config_negations:
                reinclude_roots = self._get_or_detect_repo_roots(
                    directory,
                    effective_excludes,
                    prune_ignored_gitfile_roots=prune_gitfile_roots,
                    workspace_root_only_gitignore=workspace_root_only_gitignore,
                    config_negations=config_negations,
                    heavy_dirs=heavy_dirs,
                )
        except Exception as e:
            logger.debug(f"Repo root detection failed in git discovery: {e}")
            # Detection failing is not the same as "this is not a repo": the
            # git listing may be partial, so fail closed on cleanup.
            incomplete = True
        regular_roots = set(legacy_roots).union(git_roots)
        repo_roots = list(dict.fromkeys([*legacy_roots, *git_roots, *reinclude_roots]))
        logger.debug(f"Git discovery repo roots: {repo_roots}")
        if not repo_roots and fallback_to_python and not incomplete:
            return None

        extra_git_roots = regular_roots.difference(legacy_roots)
        admission = None
        live_filter = None
        reincludes: Callable[[Path], bool] | None = None
        if config_negations or extra_git_roots:
            hard_excludes = [
                *global_excludes,
                *raw_db_excludes,
                *(p for p in exclude_patterns_local if p not in config_excludes),
            ]
            # The native matcher applies repo-local config rules even in
            # libgit2 mode unless gitignore is enabled. Keep those rules off
            # in both halves of the comparison when live would do the same.
            matcher_sources = (
                sources
                if legacy_prune_gitignored and not prune_gitfile_roots
                else ["config"]
            )
            git_admission = GitIgnoreAdmission(
                directory,
                patterns,
                config_excludes,
                hard_excludes,
                raw_db_excludes,
                backend,
                matcher_sources,
                workspace_root_only_gitignore,
            )
            path_filter = RealtimePathFilter(config=self.config, root_path=directory)
            admission, live_filter = git_admission, path_filter

            def _reincluded(path: Path) -> bool:
                return git_admission.reincludes(path) and path_filter.should_index(path)

            if config_negations:
                reincludes = _reincluded
        exclude_patterns_local.extend(raw_db_excludes)

        results: list[Path] = []
        legacy_matches = False
        # Instrumentation totals across repos
        tot_rows_tracked = 0
        tot_rows_others = 0
        tot_pathspecs = 0
        tot_capped = False

        # The caller's runtime excludes apply to the git-listed files too. One
        # list feeds both the git listing and the non-repo walk below, so a
        # pattern the caller passed cannot be honored on one portion of the tree
        # and silently dropped on the other. (Git-backed discovery previously saw
        # the config-derived excludes only; Phase 6 fix.)
        git_excludes = list(effective_excludes)
        for _pat in exclude_patterns_local:
            if _pat not in git_excludes:
                git_excludes.append(_pat)

        # For each repo, list files via Git, restricted to the subtree being indexed
        for rr in repo_roots:
            try:
                # Determine the subtree to list for this repo root
                # If the requested directory is an ancestor of the repo root, list the whole repo (start at rr)
                # If the repo root is an ancestor of the requested directory, limit to that subdir
                # Otherwise (disjoint), skip (shouldn't occur with our detection)
                start_for_repo = rr
                try:
                    directory.resolve().relative_to(rr.resolve())
                    # directory is inside rr
                    start_for_repo = directory
                except Exception:
                    try:
                        rr.resolve().relative_to(directory.resolve())
                        # rr is inside directory → start at rr
                        start_for_repo = rr
                    except Exception:
                        # Disjoint; skip
                        continue

                repo_files, stats = _git_list(
                    rr,
                    start_dir=start_for_repo,
                    include_patterns=patterns,
                    config_excludes=git_excludes,
                    filter_root=directory,
                    reincludes=reincludes,
                    require_reinclude=rr not in regular_roots,
                )
                if (
                    admission is not None
                    and live_filter is not None
                    and rr in extra_git_roots
                ):
                    # A worktree's parent may hide its directory without hiding
                    # its files. Check each path so nested repos remain visible.
                    repo_files = [
                        path
                        for path in repo_files
                        if admission.admits(path) and live_filter.should_index(path)
                    ]
                if rr in legacy_roots and stats.get("git_legacy_matches"):
                    legacy_matches = True
                logger.debug(
                    f"Git repo {rr}: {len(repo_files)} files "
                    f"(tracked={stats.get('git_rows_tracked', 0)}, "
                    f"others={stats.get('git_rows_others', 0)}, "
                    f"pathspecs={stats.get('git_pathspecs', 0)})"
                )
                tot_rows_tracked += int(stats.get("git_rows_tracked", 0))
                tot_rows_others += int(stats.get("git_rows_others", 0))
                tot_pathspecs += int(stats.get("git_pathspecs", 0))
                if bool(stats.get("git_pathspecs_capped")):
                    tot_capped = True
                if bool(stats.get("git_ls_failed")):
                    # `git ls-files` errored: the repo listing is partial, so
                    # absent paths are not deletions. Fail closed on cleanup.
                    incomplete = True
                results.extend(repo_files)
            except Exception as e:
                # If any repo fails, skip it (we'll still scan non-repo areas),
                # but record the partial listing so orphan cleanup is disabled.
                logger.debug(f"Git discovery failed for repo {rr}: {e}")
                incomplete = True
                continue

        # Scan non-repo areas by pruning repo subtrees during walk
        if fallback_to_python and legacy_roots:
            try:
                # Build a fast set of immediate children to prune, but do a general prune inside walker too
                parent_gitignores: dict[Path, list[str]] = {
                    directory: _load_gi(directory, directory)
                }
                # Build a repo-aware engine so we can control whether the workspace (non-repo)
                # side honors the CH root .gitignore (root-only) or ignores it entirely.
                indexing_config = self._indexing_config_or_none()
                _git_backend, wr_only = self._ignore_backend_and_overlay()
                # Reuse same sources selection; engine respects config overlay flag
                local_engine = self._get_or_build_ignore_engine(
                    root=directory,
                    sources=(
                        indexing_config.resolve_ignore_sources()
                        if indexing_config is not None
                        else ["config"]
                    ),
                    cfg=list(git_excludes),
                    backend=_git_backend,
                    overlay=wr_only,
                )
                scan_error_sink: list[int] = []
                non_repo_files, _ = _walk(
                    directory,
                    directory,
                    patterns,
                    exclude_patterns_local,
                    parent_gitignores,
                    ignore_engine=local_engine,
                    error_sink=scan_error_sink,
                )
                if scan_error_sink and scan_error_sink[0] > 0:
                    incomplete = True

                # Remove any files that are inside detected repo roots to avoid duplicates
                pruned_non_repo: list[Path] = []
                for fp in non_repo_files:
                    try:
                        inside_repo = False
                        for rr in legacy_roots:
                            try:
                                fp.resolve().relative_to(rr.resolve())
                                inside_repo = True
                                break
                            except Exception:
                                continue
                        if not inside_repo:
                            # The walk already applied ``local_engine`` (the
                            # native matcher reached the scanner), so files it
                            # ignores are not in ``non_repo_files``; a second
                            # per-file check here would re-run the same matcher.
                            pruned_non_repo.append(fp)
                    except Exception:
                        pruned_non_repo.append(fp)
                results.extend(pruned_non_repo)
            except Exception as e:
                # Ignore non-repo scan errors; we still return repo files. The
                # non-repo portion is now incomplete, so record it so orphan
                # cleanup is disabled.
                logger.debug(f"Non-repo walk failed in git discovery: {e}")
                incomplete = True

        # Dedup and return
        seen = set()
        uniq: list[Path] = []
        for p in results:
            s = str(p)
            if s not in seen:
                seen.add(s)
                uniq.append(p)
        # Expose instrumentation for simulate/run
        try:
            setattr(self, "_git_rows_tracked", int(tot_rows_tracked))
            setattr(self, "_git_rows_others", int(tot_rows_others))
            setattr(self, "_git_rows_total", int(tot_rows_tracked + tot_rows_others))
            setattr(self, "_git_pathspecs", int(tot_pathspecs))
            if tot_capped:
                setattr(self, "_git_pathspecs_capped", True)
        except Exception:
            pass
        # The old Git-only fallback keyed off the listing before extension
        # filtering. Neither re-included files nor new repo boundaries replace it.
        needs_walk = (
            not legacy_roots
            if fallback_to_python
            else bool(legacy_roots) and not legacy_matches
        )
        return DiscoveryResult(
            uniq,
            incomplete=(
                incomplete
                or (admission is not None and admission.failed)
                or (live_filter is not None and live_filter.is_degraded)
            ),
            needs_walk=needs_walk,
        )

    def _configured_negation_probe(self, includes: list[str]) -> _RepoRootProbeOptions:
        """Keep roots reachable through config negations eligible for traversal."""
        idx = self._indexing_config_or_none()
        get_effective = getattr(idx, "get_effective_config_excludes", None)
        if not callable(get_effective):
            return {}
        negations = tuple(p for p in get_effective() if p.startswith("!"))
        if not negations:
            return {}
        return {
            "config_negations": negations,
            "heavy_dirs": tuple(_heavy_dirs_to_skip(includes)),
        }

    # --------------------------- Repo-roots caching ---------------------------
    async def _finish_repo_root_detection(
        self, cache: _RepoRootsCache, result: DiscoveryResult
    ) -> DiscoveryResult:
        """Protect cleanup against lost roots and publish only finished probes."""
        if not cache:
            return result
        while True:
            remembered = self._remembered_repo_roots
            updated, incomplete = await asyncio.to_thread(
                self._check_missing_repo_roots, cache, remembered
            )
            result.incomplete = result.incomplete or incomplete
            # Another scan may have finished while these paths were checked.
            if remembered is self._remembered_repo_roots:
                self._remembered_repo_roots = updated
                return result

    def _check_missing_repo_roots(
        self, cache: _RepoRootsCache, remembered: dict[_RepoRootCacheKey, set[Path]]
    ) -> tuple[dict[_RepoRootCacheKey, set[Path]], bool]:
        """Keep unreadable roots and defer cleanup once for readable omissions."""
        updated = remembered.copy()
        incomplete = False
        for key, found in cache.items():
            roots = set(found)
            for repo in remembered.get(key, set()).difference(roots):
                try:
                    (repo / ".git").stat()
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError:
                    roots.add(repo)
                else:
                    if self._repo_path_is_unreadable(Path(key[0]), repo):
                        roots.add(repo)
                # A later readable check cannot prove the probe saw this root.
                incomplete = True
            if roots:
                updated[key] = roots
            else:
                updated.pop(key, None)
        return updated, incomplete

    @staticmethod
    def _repo_path_is_unreadable(scan_root: Path, repo: Path) -> bool:
        """Detect an unlistable directory anywhere on the path to a repository."""
        try:
            for directory in reversed((repo, *repo.parents)):
                if directory.is_relative_to(scan_root):
                    with os.scandir(directory) as entries:
                        next(entries, None)
        except OSError:
            return True
        return False

    def _repo_roots_cache_key(
        self,
        root: Path,
        cfg_excludes: list[str] | tuple[str, ...],
        *,
        prune_ignored_gitfile_roots: bool = False,
        workspace_root_only_gitignore: bool = False,
        config_negations: tuple[str, ...] = (),
        heavy_dirs: tuple[str, ...] = (),
    ) -> _RepoRootCacheKey:
        """Keep ordered rules and traversal policy distinct across root probes."""
        return (
            str(root.resolve()),
            tuple(cfg_excludes),
            prune_ignored_gitfile_roots,
            workspace_root_only_gitignore,
            config_negations,
            heavy_dirs,
        )

    def _get_or_detect_repo_roots(
        self,
        root: Path,
        cfg_excludes: list[str] | tuple[str, ...],
        *,
        prune_ignored_gitfile_roots: bool = False,
        workspace_root_only_gitignore: bool = False,
        config_negations: tuple[str, ...] = (),
        heavy_dirs: tuple[str, ...] = (),
    ) -> list[Path]:
        """Reuse successful root detection for identical walk inputs."""
        cache = _active_repo_roots_cache.get()
        if cache is None:
            cache = self._repo_roots_cache

        from chunkhound.utils.ignore_engine import detect_repo_roots

        key = self._repo_roots_cache_key(
            root,
            cfg_excludes,
            prune_ignored_gitfile_roots=prune_ignored_gitfile_roots,
            workspace_root_only_gitignore=workspace_root_only_gitignore,
            config_negations=config_negations,
            heavy_dirs=heavy_dirs,
        )
        cached = cache.get(key)
        if cached is not None:
            return cached
        extra: _RepoRootProbeOptions = {}
        if config_negations:
            extra["config_negations"] = config_negations
        if heavy_dirs:
            extra["heavy_dirs"] = heavy_dirs
        roots = detect_repo_roots(
            root,
            cfg_excludes,
            prune_ignored_gitfile_roots=prune_ignored_gitfile_roots,
            workspace_root_only_gitignore=workspace_root_only_gitignore,
            **extra,
        )
        cache[key] = roots
        return roots

    def _walk_directory_with_excludes(
        self,
        directory: Path,
        patterns: list[str],
        exclude_patterns: list[str],
        ignore_engine_obj: _IgnoreMatcher | None = None,
        ignore_engine_args: dict[str, Any] | None = None,
    ) -> DiscoveryResult:
        """Walk ``directory`` for files matching the include patterns.

        Enumeration runs through ``chunkhound_native.scan_files_with_errors``
        (via ``walk_directory_tree``); include/exclude filtering, the ignore engine and
        the ``HEAVY_DIRS`` skip list are all applied by that one path.

        Args:
            directory: Root directory to walk
            patterns: File patterns to include
            exclude_patterns: Patterns to exclude (applied to both files and directories)

        Returns:
            List of file paths that match include patterns and don't match exclude patterns
        """
        # Resolve directory path once at the beginning for consistent comparison
        directory = directory.resolve()

        # Pre-load root gitignore (consistent with parallel mode)
        parent_gitignores: dict[Path, list[str]] = {}
        if ignore_engine_obj is None:
            parent_gitignores[directory] = load_gitignore_patterns(directory, directory)
        else:
            parent_gitignores[directory] = []

        # Use shared directory traversal logic
        scan_error_sink: list[int] = []
        files, _ = walk_directory_tree(
            directory,
            directory,
            patterns,
            exclude_patterns,
            parent_gitignores,
            ignore_engine=ignore_engine_obj,
            error_sink=scan_error_sink,
        )
        # The native scanner tolerates an unreadable subtree; flag it so the
        # caller disables orphan cleanup for this run.
        incomplete = bool(scan_error_sink and scan_error_sink[0] > 0)
        return DiscoveryResult(files, incomplete=incomplete)
