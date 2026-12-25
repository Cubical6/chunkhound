"""Process-wide, best-effort local JSONL decision logging.

Writes are synchronous and unbuffered between calls. No analytics uploader or
native extension is involved; callers must opt in through configuration.
"""

import errno
import json
import math
import os
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO
from uuid import uuid4

from loguru import logger

from chunkhound.version import __version__

_LOCK_TIMEOUT_S = 0.1
_LOCK_RETRY_INTERVAL_S = 0.005
_path: Path | None = None
_max_size_bytes: float = 50 * 1024 * 1024
_lock = Lock()
# Without this, every record in a research run could stall the event loop
# for the full timeout.
_lock_timed_out = False


@dataclass(frozen=True)
class _TraceContext:
    trace_id: str
    parent_trace_id: str | None = None
    tool: str | None = None


_trace: ContextVar[_TraceContext | None] = ContextVar(
    "decision_log_trace", default=None
)


def _debug_failure(action: str) -> None:
    # Even a failing logging sink must not interfere with the caller.
    try:
        logger.opt(exception=True).debug("Decision log {} failed", action)
    except Exception:
        pass


def _rotation_path(path: Path) -> Path:
    """Return the location of the previous log generation."""
    return path.with_name(path.name + ".1")


def _lock_path(path: Path) -> Path:
    """Return the location of the sidecar used to coordinate writers."""
    return path.with_name(path.name + ".lock")


def _same_location(path: Path, other: Path) -> bool:
    """Check resolved paths and detect hard links between existing files."""
    return path == other or (path.exists() and other.exists() and path.samefile(other))


def _database_conflict(config: Any, path: Path) -> str | None:
    """Name the log file or sidecar that would touch the configured database."""
    database = getattr(config, "database", None)
    if database is None or database.path is None or str(database.path) == ":memory:":
        return None

    # A missing configured directory could become a legacy database file if
    # logging creates a file at that location first.
    database_paths = {
        database.path.resolve(),
        # Only resolve the location; get_db_path also validates LanceDB leftovers.
        database._resolve_db_path(create_dirs=False).resolve(),
    }
    for role, candidate in (
        ("log file", path),
        ("rotation file", _rotation_path(path)),
        ("lock file", _lock_path(path)),
    ):
        resolved = candidate.resolve()
        if any(_same_location(resolved, db_path) for db_path in database_paths):
            return role
    return None


def configure(config: Any, target_dir: Path) -> None:
    """Replace settings and reset lock contention; missing settings disable logging.

    Relative paths start at the project root. The resolved log must stay inside
    the project's log directory, use the JSON Lines suffix, and keep the database
    separate from the log and its sidecars. Configuration never creates files
    or directories; a refused path leaves logging disabled.
    """
    global _path, _max_size_bytes, _lock_timed_out
    with _lock:
        _path = None
        _lock_timed_out = False
        try:
            settings = getattr(config, "decision_log", None)
            if settings is None or not settings.enabled:
                return
            path = (
                Path(settings.path).expanduser()
                if settings.path is not None
                else Path(".chunkhound/decisions.jsonl")
            )
            project_root = Path(target_dir).resolve()
            log_dir = (project_root / ".chunkhound").resolve()
            path = (path if path.is_absolute() else project_root / path).resolve()
            if path == log_dir or not path.is_relative_to(log_dir):
                logger.warning(
                    "Decision log disabled: path must be inside the project's "
                    "resolved .chunkhound directory (outside paths are refused)"
                )
                return
            if path.suffix != ".jsonl":
                logger.warning(
                    "Decision log disabled: resolved path must end in .jsonl"
                )
                return
            if conflict := _database_conflict(config, path):
                logger.warning(
                    "Decision log disabled: {} conflicts with the database", conflict
                )
                return
            _max_size_bytes = settings.max_size_mb * 1024 * 1024
            _path = path
        except Exception:
            _debug_failure("configuration")


def is_enabled() -> bool:
    """Whether a local decision log has been enabled for this process."""
    return _path is not None


@contextmanager
def trace(tool: str | None = None) -> Iterator[str]:
    """Scope a fresh trace and inherit its parent's tool unless one is supplied."""
    previous = _trace.get()
    trace_id = uuid4().hex
    parent_trace_id = previous.trace_id if previous else None
    if tool is None and previous is not None:
        tool = previous.tool
    token = _trace.set(_TraceContext(trace_id, parent_trace_id, tool))
    try:
        yield trace_id
    finally:
        _trace.reset(token)


def single_hop_payload(
    *,
    query: str,
    page_size: int,
    path_filter: str | None,
    provider: str | None,
    model: str | None,
    strategy_reason: str,
    n_returned: int,
    elapsed_s: float,
) -> dict[str, Any]:
    """Shared single-hop record fields for indexed and commit-scoped search."""
    return {
        "query": query,
        "page_size": page_size,
        "has_path_filter": bool(path_filter),
        "provider": provider,
        "model": model,
        "strategy_reason": strategy_reason,
        "n_returned": n_returned,
        "elapsed_s": elapsed_s,
    }


def record_diff_searches(
    queries: list[str],
    results: list[tuple[list[dict[str, Any]], dict[str, Any]]],
    *,
    start_time: float,
    page_size: int,
    path_filter: str | None,
    embedding_manager: Any,
    provider: str | None,
    model: str | None,
) -> None:
    """Record each successful diff query without affecting its search outcome."""
    try:
        elapsed_s = time.perf_counter() - start_time
        embedding_provider = embedding_manager.get_provider(provider)
        for query, (rows, _) in zip(queries, results):
            payload = single_hop_payload(
                query=query,
                page_size=page_size,
                path_filter=path_filter,
                provider=provider or embedding_provider.name,
                model=model or embedding_provider.model,
                strategy_reason="diff",
                n_returned=len(rows),
                elapsed_s=elapsed_s,
            )
            payload["vector_source"] = "diff"
            with trace():
                record("single_hop_search", payload)
    except Exception:
        _debug_failure("record diff searches")


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Mapping):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _mkdir_private(path: Path) -> None:
    # mkdir(parents=True) uses default permissions for intermediate directories.
    try:
        path.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        _mkdir_private(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def _try_file_lock(stream: BinaryIO) -> bool:
    """Attempt an exclusive lock without waiting; return false only on contention."""
    if sys.platform == "win32":
        import msvcrt

        # Windows permits locking a byte range beyond EOF.
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno == errno.EACCES:
                return False
            raise
    else:
        import fcntl

        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return False
            raise
    return True


def _acquire_file_lock(stream: BinaryIO) -> None:
    """Wait briefly for the lock, or probe once if the last attempt timed out.

    Raises:
        TimeoutError: The sidecar lock remained held by another writer.
    """
    global _lock_timed_out
    deadline = time.monotonic() + (0 if _lock_timed_out else _LOCK_TIMEOUT_S)
    while not _try_file_lock(stream):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _lock_timed_out = True
            raise TimeoutError("Decision log lock is held by another writer")
        time.sleep(min(_LOCK_RETRY_INTERVAL_S, remaining))
    _lock_timed_out = False


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """Hold the sidecar lock across an append and any preceding rotation."""
    # Keep the sidecar in place: locking the log inode would not survive rotation.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as stream:
        _acquire_file_lock(stream)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def record(event: str, payload: Mapping[str, Any]) -> None:
    """Append one event with authoritative Schema v1 common fields.

    Without an explicit trace scope, each record gets an independent trace ID.
    Records without an originating tool are attributed to search. Lock timeouts
    and other write failures drop the record without affecting the caller.
    """
    if not is_enabled():
        return
    try:
        with _lock:
            path = _path
            if path is None:
                return
            context = _trace.get() or _TraceContext(uuid4().hex)
            data = {
                **payload,
                "schema_version": 1,
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event,
                "trace_id": context.trace_id,
                "parent_trace_id": context.parent_trace_id,
                "tool": context.tool if context.tool is not None else "search",
                "chunkhound_version": __version__,
            }
            line = json.dumps(_json_safe(data), default=str, allow_nan=False) + "\n"
            _mkdir_private(path.parent)
            with _file_lock(_lock_path(path)):
                if path.exists() and path.stat().st_size > _max_size_bytes:
                    path.replace(_rotation_path(path))
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
                flags |= getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(path, flags, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as stream:
                    stream.write(line)
    except Exception:
        _debug_failure("write")
