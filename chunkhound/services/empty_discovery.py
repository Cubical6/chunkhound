"""Protect indexed files when a complete discovery returns no files."""

import asyncio
import os
import stat
from pathlib import Path

from loguru import logger

from chunkhound.core.utils.path_utils import path_in_cleanup_scope
from chunkhound.interfaces.database_provider import DatabaseProvider


def _count_files_to_keep(
    db: DatabaseProvider, base_directory: Path, cleanup_scope: str | None
) -> int:
    """Count all in-scope entries to retain if any file is not proven gone."""
    paths = [
        row["path"]
        for row in db.execute_query("SELECT path FROM files", [])
        if path_in_cleanup_scope(row["path"], cleanup_scope)
    ]
    for path in paths:
        try:
            info = os.stat(base_directory / path)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            # An inaccessible path is not evidence that its file is gone.
            return len(paths)
        if stat.S_ISREG(info.st_mode):
            return len(paths)
    return 0


async def warn_on_empty_discovery(
    db: DatabaseProvider,
    directory: Path,
    base_directory: Path,
    cleanup_scope: str | None,
    do_cleanup: bool,
) -> bool:
    """Warn about a complete empty discovery and return whether cleanup may run."""
    kept_count = 0
    if do_cleanup:
        kept_count = await asyncio.to_thread(
            _count_files_to_keep, db, base_directory, cleanup_scope
        )
    if kept_count:
        logger.warning(
            "Discovery found no files in {} although indexed files still exist "
            "there or could not be checked. Indexed files kept: {}. "
            "Check the include, exclude, and ignore settings. To remove these "
            "entries anyway, delete the index database and index again.",
            directory,
            kept_count,
        )
        return False

    logger.warning("Discovery found no files in {}", directory)
    return do_cleanup
