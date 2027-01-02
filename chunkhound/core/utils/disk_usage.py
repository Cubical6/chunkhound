"""Measure database disk usage and expose the optional embedding preflight."""

import stat
from pathlib import Path

from loguru import logger

from chunkhound.core.exceptions import DiskUsageLimitExceededError
from chunkhound.utils.duckdb_paths import is_memory_db_path


def get_database_size_bytes(db_path: Path | str) -> int | None:
    """Measure a database directory or file plus readable WAL, if present."""
    path = Path(db_path)
    try:
        info = path.stat()
    except FileNotFoundError:
        return None

    if stat.S_ISDIR(info.st_mode):
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())

    size = info.st_size
    try:
        size += path.with_name(f"{path.name}.wal").stat().st_size
    except OSError:
        pass
    return size


def check_disk_usage_limit(
    db_path: Path | str, limit_mb: float | None
) -> DiskUsageLimitExceededError | None:
    """Report a reached limit without blocking writes on measurement failures."""
    if limit_mb is None or is_memory_db_path(db_path):
        return None

    try:
        size = get_database_size_bytes(db_path)
    except (OSError, TypeError, ValueError) as error:
        logger.warning("Failed to check disk usage: {}", error)
        return None
    if size is None:
        return None

    size_mb = size / (1024**2)
    if size_mb >= limit_mb:
        return DiskUsageLimitExceededError(current_size_mb=size_mb, limit_mb=limit_mb)
    return None


def check_embedding_disk_usage_limit(
    database_provider: object,
) -> DiskUsageLimitExceededError | None:
    """Consult the provider's limit only when it reports a disk usage error."""
    check = getattr(database_provider, "check_disk_usage_limit", None)
    if not callable(check):
        return None
    result = check()
    return result if isinstance(result, DiskUsageLimitExceededError) else None
