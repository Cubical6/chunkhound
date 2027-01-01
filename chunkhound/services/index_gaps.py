"""Report known limits on the indexed evidence used by a query."""

from __future__ import annotations

import asyncio
import errno
import stat
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from chunkhound.core.utils.path_utils import (
    get_relative_path_safe,
    normalize_path_for_lookup,
)
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseRustPipelineInProgressError,
)
from chunkhound.utils.path_filter import normalize_path_filter, path_matches_filter
from chunkhound.utils.path_scope import WARNING_PREFIX

if TYPE_CHECKING:
    from chunkhound.database_factory import DatabaseServices
    from chunkhound.embeddings import EmbeddingManager
    from chunkhound.interfaces.database_provider import DatabaseProvider


_INDEX_CONTENTS = (
    "SELECT EXISTS(SELECT 1 FROM chunks) AS has_chunks, "
    "EXISTS(SELECT 1 FROM files) AS has_files"
)
_PARSE_FAILURES = """
    SELECT f.path FROM files f
    WHERE (f.skip_reason = 'timeout' OR starts_with(f.skip_reason, 'parse_error:'))
      AND (f.modified_time IS NOT NULL OR f.content_hash IS NOT NULL)
      AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.file_id = f.id)
    """
_INCOMPLETE_DATA = """
    SELECT path FROM files WHERE modified_time IS NULL AND content_hash IS NULL
    """
_DELETE_FAILURE_ROWS = """
    SELECT path, NULL AS directory FROM files
    WHERE path IN (SELECT unnest(?::VARCHAR[]))
    UNION ALL
    SELECT files.path, failed.directory
    FROM files JOIN unnest(?::VARCHAR[]) AS failed(directory)
      ON files.path = failed.directory
      OR starts_with(files.path, failed.directory || '/')
    """
_BUSY_ERRORS = (DatabaseCompactionInProgressError, DatabaseRustPipelineInProgressError)
INDEXED_HITS_METADATA = "_has_indexed_hits"
_WINERROR_CANNOT_RESOLVE_FILENAME = 1921

EMPTY_INDEX_CLI = (
    "The index is empty; run `chunkhound index` with the same project path "
    "and database settings."
)
EMPTY_INDEX_SERVER = "The index is empty; check `daemon_status` and retry."
EMPTY_INDEX_READ_ONLY = (
    "The index is empty and database.read_only (--read-only) prevents indexing; "
    "stop the MCP server, turn read-only off and run `chunkhound index` "
    "with the same project path and database settings."
)
EMPTY_INDEX_REALTIME_DISABLED = (
    "The index is empty and mcp.realtime_indexing=false prevents indexing; "
    "stop the MCP server and run `chunkhound index` with the same project path "
    "and database settings."
)


@dataclass
class IndexGapState:
    """Keep the indexing history that cannot be read from the database."""

    live_failures: set[Path] = field(default_factory=set)
    scanning: bool = False
    scan_succeeded: bool = False
    last_scan_failed: bool = False
    scan_discovery_incomplete: bool = False
    started_empty: bool | None = False
    empty_index_advice: str = EMPTY_INDEX_CLI
    live_discovery_failures: dict[Path, tuple[bool, float]] = field(
        default_factory=dict
    )
    failed_file_deletes: set[str] = field(default_factory=set)
    failed_directory_deletes: dict[str, float] = field(default_factory=dict)
    confirmed_paths: dict[str, float] = field(default_factory=dict)
    directory_delete_events: dict[str, float] = field(default_factory=dict)
    directory_failure_tokens: dict[str, object] = field(default_factory=dict)

    def record_discovery_failures(self, paths: dict[Path, bool]) -> None:
        """Remember unlisted directories and unreadable entries."""
        recorded_at = time.monotonic()
        for path, is_directory in paths.items():
            self.live_discovery_failures[path] = (is_directory, recorded_at)

    def record_live_listing(self, directory: Path, started_at: float) -> None:
        """Retire older failures covered by a completed listing."""
        self.live_discovery_failures = {
            path: failure
            for path, failure in self.live_discovery_failures.items()
            if failure[1] >= started_at or not path.is_relative_to(directory)
        }

    def record_scan_discovery(self, incomplete: bool, started_at: float) -> None:
        """Preserve live failures that a clean scan may have missed."""
        self.scan_discovery_incomplete = incomplete
        if not incomplete:
            self.live_discovery_failures = {
                path: failure
                for path, failure in self.live_discovery_failures.items()
                if failure[1] >= started_at
            }

    def confirmed_after(self, path: str, boundary: float) -> bool:
        """Check whether confirmed live work began after the delete event."""
        started_at = self.confirmed_paths.get(path)
        return started_at is not None and started_at > boundary

    def record_file_delete_failure(
        self, path: Path, provider: DatabaseProvider, queued_at: float
    ) -> None:
        """Remember the database key unless newer work has already repaired it."""
        relative = _delete_path(path, provider.get_base_directory())
        if relative is None:
            return
        boundary = self.directory_delete_boundary(relative, queued_at)
        if not self.confirmed_after(relative, boundary):
            self.failed_file_deletes.add(relative)

    def record_directory_delete_event(self, directory: str, received_at: float) -> None:
        """Keep the newest delete boundary even when pending work is coalesced."""
        self.directory_delete_events[directory] = received_at
        if directory in self.failed_directory_deletes:
            self.record_directory_delete_failure(directory, received_at)

    def directory_delete_boundary(self, path: str, queued_at: float) -> float:
        """Include coalesced deletes covering the path or any of its ancestors."""
        boundary = max(queued_at, self.directory_delete_events.get(path, queued_at))
        for parent in Path(path).parents:
            key = str(parent) if parent.is_absolute() else parent.as_posix()
            boundary = max(boundary, self.directory_delete_events.get(key, boundary))
        return boundary

    def record_directory_delete_failure(self, directory: str, queued_at: float) -> None:
        """Remember an unconfirmed cleanup without losing a newer boundary."""
        boundary = self.directory_delete_boundary(directory, queued_at)
        self.failed_directory_deletes[directory] = max(
            self.failed_directory_deletes.get(directory, boundary), boundary
        )
        # Two attempts can fail at the same event boundary.
        self.directory_failure_tokens[directory] = object()

    def confirm_directory_listing(
        self,
        directory: str,
        prior_failure: object | None,
        paths: Iterable[Path],
        provider: DatabaseProvider,
    ) -> None:
        """Carry the unresolved rows forward without clearing a concurrent failure."""
        if prior_failure is None:
            return
        if self.directory_failure_tokens.get(directory) is not prior_failure:
            return

        boundary = self.failed_directory_deletes[directory]
        for path in paths:
            self.record_file_delete_failure(path, provider, boundary)
        del self.failed_directory_deletes[directory]
        del self.directory_failure_tokens[directory]

    def confirm_live_path(
        self, path: Path, provider: DatabaseProvider, started_at: float
    ) -> None:
        """Clear path failures and remember when the confirmed work began."""
        self.live_failures.discard(path)
        relative = _delete_path(path, provider.get_base_directory())
        if relative is None:
            return
        self.failed_file_deletes.discard(relative)
        self.confirmed_paths[relative] = max(
            self.confirmed_paths.get(relative, started_at), started_at
        )

    def copy_for_query(self) -> IndexGapState:
        """Isolate the observations from live work while a query is in flight."""
        return replace(
            self,
            live_failures=self.live_failures.copy(),
            live_discovery_failures=self.live_discovery_failures.copy(),
            failed_file_deletes=self.failed_file_deletes.copy(),
            failed_directory_deletes=self.failed_directory_deletes.copy(),
            confirmed_paths=(
                self.confirmed_paths.copy() if self.failed_directory_deletes else {}
            ),
            directory_delete_events={},
            directory_failure_tokens={},
        )

    @contextmanager
    def directory_scan(self) -> Iterator[None]:
        """Track the outcome of a scan without treating cancellation as failure."""
        self.scanning = True
        try:
            yield
        except Exception:
            self.last_scan_failed = True
            raise
        else:
            self.scan_succeeded = True
            self.last_scan_failed = False
        finally:
            self.scanning = False

    async def record_startup(self, provider: DatabaseProvider) -> None:
        """Check whether monitoring is starting before the index has any content."""
        try:
            rows = await asyncio.to_thread(provider.execute_query, _INDEX_CONTENTS)
            self.started_empty = not rows[0]["has_chunks"]
        except Exception:
            self.started_empty = None


@dataclass
class IndexGapSnapshot:
    """Hold the independent observations made at one edge of a query."""

    state: IndexGapState
    has_chunks: bool | None = None
    has_files: bool = False
    parse_failures: set[str] = field(default_factory=set)
    incomplete_data: set[str] = field(default_factory=set)
    live_failures: set[str] = field(default_factory=set)
    check_failed: bool = False
    database_busy: bool = False
    missing_embeddings: dict[str, int] = field(default_factory=dict)
    embedding_count_busy: bool = False
    discovery_incomplete: bool = False


def is_missing_discovery_path(error: OSError) -> bool:
    """Distinguish broken paths from uncertain filesystem states."""
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError))
        or error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)
        or getattr(error, "winerror", None) == _WINERROR_CANNOT_RESOLVE_FILENAME
    )


def _discovery_failure_in_scope(
    path: Path, root: Path, is_directory: bool, path_filter: str
) -> bool:
    """Match known discovery gaps without probing the filesystem."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    if not relative.parts or ".." in relative.parts:
        return True
    normalized = relative.as_posix().replace("\\", "/")
    if not is_directory:
        return path_matches_filter(normalized, path_filter)
    if path_matches_filter(f"{normalized}/", path_filter):
        return True

    # A descendant filter must start with a directory suffix on a segment boundary.
    segments = normalized.split("/")
    return any(
        path_filter.startswith("/".join(segments[start:]) + "/")
        for start in range(len(segments))
    )


def _discovery_failure_remains(path: Path, is_directory: bool) -> bool:
    """Keep uncertain entries but not directories that no longer exist as such."""
    try:
        mode = path.stat().st_mode
    except OSError as error:
        return not is_missing_discovery_path(error)
    return not is_directory or stat.S_ISDIR(mode)


def _live_path(path: Path, root: Path) -> str | None:
    """Use the indexed path if possible, keeping uncertain filesystem states."""
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError):
        pass
    try:
        path = get_relative_path_safe(path, root)
    except (OSError, RuntimeError, ValueError):
        if path.is_relative_to(root):
            path = path.relative_to(root)
    return path.as_posix()


def _delete_path(path: Path, root: Path) -> str | None:
    """Use the delete lookup spelling, skipping paths with no valid index key."""
    try:
        return normalize_path_for_lookup(path, root)
    except (OSError, RuntimeError, ValueError):
        return None


def _missing_embeddings(
    services: DatabaseServices,
    embedding_manager: EmbeddingManager,
    path_filter: str | None,
) -> dict[str, int]:
    """Check the embedding space selected for this query."""
    if not embedding_manager.list_providers():
        return {}
    try:
        provider = embedding_manager.get_provider()
    except ValueError:
        return {}

    from chunkhound.core.embedding_dimensions import configured_embedding_dims

    config = services.indexing_coordinator.config
    excludes = config.indexing.get_effective_config_excludes() if config else None
    return services.embedding_service.count_chunks_without_usable_embeddings_by_path(
        provider.name,
        provider.model,
        configured_embedding_dims(provider),
        path_filter,
        excludes,
    )


def _collect(
    services: DatabaseServices,
    state: IndexGapState,
    path_filter: str | None,
    embedding_manager: EmbeddingManager | None,
) -> IndexGapSnapshot:
    """Check each database cause independently and inspect failed live paths."""
    provider = services.provider
    snapshot = IndexGapSnapshot(state)
    root = provider.get_base_directory()
    snapshot.live_failures = {
        relative
        for path in state.live_failures
        if (relative := _live_path(path, root)) is not None
        and (path_filter is None or path_matches_filter(relative, path_filter))
    }
    snapshot.discovery_incomplete = state.scan_discovery_incomplete or any(
        _discovery_failure_remains(path, is_directory)
        for path, (is_directory, _) in state.live_discovery_failures.items()
        if path_filter is None
        or _discovery_failure_in_scope(path, root, is_directory, path_filter)
    )

    def query(sql: str, params: list[Any] | None = None) -> list[dict[str, Any]] | None:
        """Keep the other causes visible if this particular SQL check fails."""
        try:
            if params is None:
                return provider.execute_query(sql)
            return provider.execute_query(sql, params)
        except _BUSY_ERRORS:
            snapshot.database_busy = True
        except Exception:
            snapshot.check_failed = True
        return None

    contents = query(_INDEX_CONTENTS)
    if contents:
        snapshot.has_chunks = contents[0]["has_chunks"]
        snapshot.has_files = contents[0]["has_files"]
    for sql, paths in (
        (_PARSE_FAILURES, snapshot.parse_failures),
        (_INCOMPLETE_DATA, snapshot.incomplete_data),
    ):
        for row in query(sql) or ():
            path = row["path"]
            if path_filter is None or path_matches_filter(path, path_filter):
                paths.add(path)
    failed_files = state.failed_file_deletes
    failed_directories = state.failed_directory_deletes
    if failed_files or failed_directories:
        rows = query(
            _DELETE_FAILURE_ROWS, [list(failed_files), list(failed_directories)]
        )
        for row in rows or ():
            path, directory = row["path"], row["directory"]
            if directory is not None and state.confirmed_after(
                path, failed_directories[directory]
            ):
                continue
            if path_filter is None or path_matches_filter(path, path_filter):
                snapshot.live_failures.add(path)
    if embedding_manager is not None:
        try:
            snapshot.missing_embeddings = _missing_embeddings(
                services, embedding_manager, path_filter
            )
        except _BUSY_ERRORS:
            snapshot.embedding_count_busy = True
        except Exception:
            snapshot.check_failed = True
    return snapshot


async def collect_index_gaps(
    services: DatabaseServices,
    path: str | None,
    embedding_manager: EmbeddingManager | None = None,
) -> IndexGapSnapshot:
    """Read query-time gap evidence without blocking or sharing live state."""
    path_filter = normalize_path_filter(path)
    state = services.indexing_coordinator.index_gaps
    snapshot = state.copy_for_query()
    return await asyncio.to_thread(
        _collect, services, snapshot, path_filter, embedding_manager
    )


def _sample(paths: set[str]) -> str:
    """Show a few bounded, single-line paths without breaking the code spans."""
    samples = []
    for path in sorted(paths)[:3]:
        text = " ".join(path[:160].splitlines()).replace("`", "｀")
        samples.append(f"`{text}{'…' if len(path) > 160 else ''}`")
    return ", ".join(samples)


def _file_count(paths: set[str]) -> str:
    return f"{len(paths)} {'file' if len(paths) == 1 else 'files'}"


def _contents_warning(
    state: IndexGapState,
    contents: IndexGapSnapshot,
    scan_failed: bool,
    *,
    observed_empty: bool = False,
) -> str | None:
    """Describe the observed contents in light of the scan history."""
    if contents.has_chunks is False:
        if state.scanning:
            return "The index is still being built; check `daemon_status` and retry."
        if contents.has_files or state.scan_succeeded:
            return "The index holds no searchable content."
        return state.empty_index_advice
    if (
        contents.has_chunks
        and state.started_empty is not None
        and (state.started_empty or observed_empty)
        and not state.scan_succeeded
        and not scan_failed
    ):
        return (
            "The first scan of this index has not finished, "
            "so results may be incomplete."
        )
    return None


def has_indexed_hits(hits: Iterable[dict[str, Any]]) -> bool:
    """Check whether retrieval used the project index rather than only revisions."""
    return any(hit.get("source_provenance") != "transient" for hit in hits)


def index_gap_warnings(
    before: IndexGapSnapshot,
    after: IndexGapSnapshot | None = None,
    *,
    indexed_hits: bool = False,
) -> list[str]:
    """Report each observed cause, preferring stored failures over live failures."""
    observations = (before, after) if after is not None else (before,)
    warnings = []
    scan_failed = any(item.state.last_scan_failed for item in observations)
    # New chunks make the empty warning obsolete, but not the earlier scan state.
    after_contents = after
    if indexed_hits and after is not None and after.has_chunks is None:
        after_contents = replace(after, has_chunks=True)
    before_contents = before
    if (
        before.has_chunks is False
        and after_contents is not None
        and after_contents.has_chunks is True
    ):
        before_contents = after_contents
    contents = _contents_warning(
        before.state,
        before_contents,
        scan_failed,
        observed_empty=before.has_chunks is False,
    )
    if contents is None and after_contents is not None:
        now = after_contents
        if now.has_chunks is None and now.database_busy:
            now = before
        contents = _contents_warning(after_contents.state, now, scan_failed)
    if contents:
        warnings.append(contents)

    parse: set[str] = set().union(*(item.parse_failures for item in observations))
    incomplete: set[str] = set().union(*(item.incomplete_data for item in observations))
    live: set[str] = set().union(*(item.live_failures for item in observations))
    live -= parse | incomplete
    if parse:
        verb = "is" if len(parse) == 1 else "are"
        warnings.append(
            f"{_file_count(parse)} {verb} missing from the index "
            f"after a parse failure: {_sample(parse)}."
        )
    if incomplete:
        verb = "has" if len(incomplete) == 1 else "have"
        warnings.append(
            f"{_file_count(incomplete)} {verb} incomplete index data and may be "
            f"missing or outdated: {_sample(incomplete)}."
        )
    if live:
        warnings.append(
            f"{_file_count(live)} failed to update live and may be missing or "
            f"outdated in the index: {_sample(live)}."
        )
    if scan_failed:
        warnings.append(
            "The last directory scan failed; check `daemon_status` for details."
        )
    if any(item.discovery_incomplete for item in observations):
        warnings.append("File discovery was incomplete.")
    missing: dict[str, int] = {}
    for item in observations:
        for path, count in item.missing_embeddings.items():
            missing[path] = max(missing.get(path, 0), count)
    if missing:
        paths = set(missing)
        total = sum(missing.values())
        if total == 1:
            chunks, verb, pronoun = "chunk", "has", "it"
        else:
            chunks, verb, pronoun = "chunks", "have", "them"
        warnings.append(
            f"{total} {chunks} in {_file_count(paths)} {verb} no embedding that "
            f"semantic search can use, so it cannot find {pronoun}; "
            f"regex search can: {_sample(paths)}."
        )
    # Either edge can supply the SQL evidence when the other is busy.
    database_checks_busy = all(item.database_busy for item in observations)
    embedding_checks_busy = all(item.embedding_count_busy for item in observations)
    if (
        database_checks_busy
        or embedding_checks_busy
        or any(
            item.check_failed
            or (item.state.started_empty is None and not item.state.scan_succeeded)
            for item in observations
        )
    ):
        warnings.append("Could not check whether the index is complete.")
    return [WARNING_PREFIX + warning for warning in warnings]


async def finish_index_gap_check(
    services: DatabaseServices,
    path: str | None,
    before: IndexGapSnapshot | None,
    embedding_manager: EmbeddingManager | None = None,
    *,
    indexed_hits: bool = False,
) -> list[str]:
    """Combine the gap evidence from before and after the query, if enabled."""
    if before is None:
        return []
    after = await collect_index_gaps(services, path, embedding_manager)
    return index_gap_warnings(before, after, indexed_hits=indexed_hits)
