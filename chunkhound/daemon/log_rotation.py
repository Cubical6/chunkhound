"""Fork-only log rotation keeps previous daemon output across restarts."""

import shutil
from pathlib import Path

DAEMON_LOG_BACKUPS = 3


def rotate_daemon_log(log_path: Path, backups: int = DAEMON_LOG_BACKUPS) -> None:
    """Save previous output best-effort, leaving truncation to the caller."""
    try:
        if log_path.stat().st_size == 0:
            return
    except OSError:
        return

    temp = log_path.with_name(f"{log_path.name}.rotating")
    try:
        shutil.copy2(log_path, temp)
        for index in range(backups - 1, 0, -1):
            try:
                log_path.with_name(f"{log_path.name}.{index}").replace(
                    log_path.with_name(f"{log_path.name}.{index + 1}")
                )
            except OSError:
                pass

        first = log_path.with_name(f"{log_path.name}.1")
        if not first.exists() and not first.is_symlink():
            temp.replace(first)
    except OSError:
        pass
    finally:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
