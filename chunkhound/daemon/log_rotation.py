"""Fork-only log rotation keeps previous daemon output across restarts."""

import os
import shutil
import tempfile
from pathlib import Path

DAEMON_LOG_BACKUPS = 3


def rotate_daemon_log(log_path: Path, backups: int = DAEMON_LOG_BACKUPS) -> None:
    """Save previous output best-effort, leaving truncation to the caller."""
    if backups < 1:
        return
    try:
        if log_path.stat().st_size == 0:
            return
        fd, temp_name = tempfile.mkstemp(
            dir=log_path.parent, prefix=f"{log_path.name}.", suffix=".rotating"
        )
    except OSError:
        return

    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as destination, log_path.open("rb") as source:
            shutil.copyfileobj(source, destination)
        try:
            shutil.copystat(log_path, temp)
        except OSError:
            try:
                shutil.copymode(log_path, temp)
            except OSError:
                pass

        chflags = getattr(os, "chflags", None)
        if chflags is not None:
            try:
                chflags(temp, 0)
            except OSError:
                pass

        for index in range(backups - 1, 0, -1):
            try:
                log_path.with_name(f"{log_path.name}.{index}").replace(
                    log_path.with_name(f"{log_path.name}.{index + 1}")
                )
            except OSError:
                pass

        temp.replace(log_path.with_name(f"{log_path.name}.1"))
    except OSError:
        pass
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
