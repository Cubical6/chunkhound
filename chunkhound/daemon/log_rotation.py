"""Fork-only log rotation keeps previous daemon output across restarts."""

import os
import shutil
import stat
import tempfile
from pathlib import Path

DAEMON_LOG_BACKUPS = 3
_BLOCKING_FLAGS = (
    stat.UF_IMMUTABLE | stat.UF_APPEND | stat.SF_IMMUTABLE | stat.SF_APPEND
)
_NOUNLINK_FLAGS = stat.UF_NOUNLINK | stat.SF_NOUNLINK


def rotate_daemon_log(log_path: Path, backups: int = DAEMON_LOG_BACKUPS) -> None:
    """Save previous output best-effort, leaving truncation to the caller."""
    if backups < 1:
        return
    try:
        st = log_path.stat()
        # Skip logs with immutable or append-only flags or that cannot be
        # opened for writing.
        if st.st_size == 0 or getattr(st, "st_flags", 0) & _BLOCKING_FLAGS:
            return
        os.close(os.open(log_path, os.O_WRONLY))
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
            flags = getattr(os.stat(temp), "st_flags", 0)
            if flags & _NOUNLINK_FLAGS:
                try:
                    chflags(temp, flags & ~_NOUNLINK_FLAGS)
                except OSError:
                    return
                if getattr(os.stat(temp), "st_flags", 0) & _NOUNLINK_FLAGS:
                    return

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
