"""Coordinate daemon database work with startup and forced termination."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock


class WorkLockUnavailableError(RuntimeError):
    """Report that exclusive access could not be established safely."""


_mutex = threading.Lock()
_lock: FileLock | None = None
_holders = 0
_closed = False


def _file_lock(path: Path) -> FileLock:
    """Keep the coordination file in place across releases."""
    return FileLock(path, thread_local=False, preserve_lock_file=True)


def configure(path: Path) -> None:
    """Enable protection before the daemon starts accepting work."""
    global _lock
    with _mutex:
        if _lock is not None:
            raise RuntimeError("Daemon database work lock is already configured")
        path.parent.mkdir(parents=True, exist_ok=True)
        _lock = _file_lock(path)


@contextmanager
def hold() -> Iterator[None]:
    """Protect a section until the last overlapping worker leaves."""
    global _holders
    lock = _lock
    if lock is None:
        yield
        return

    with _mutex:
        if _closed:
            # The providers also use this module when their classes are defined.
            from chunkhound.providers.database.serial_executor import (
                DatabaseTemporarilyUnavailableError,
            )

            raise DatabaseTemporarilyUnavailableError(
                "Daemon is shutting down; new database work is refused"
            )
        if _holders == 0:
            lock.acquire()
        _holders += 1
    try:
        yield
    finally:
        with _mutex:
            _holders -= 1
            if _holders == 0:
                lock.release()


def close_if_idle() -> bool:
    """Close admission without waiting for a worker entering or doing work."""
    global _closed
    if _lock is None:
        return True
    if not _mutex.acquire(blocking=False):
        return False
    try:
        if _holders:
            return False
        _closed = True
        return True
    finally:
        _mutex.release()


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """Try to prevent database work without waiting for the current owner."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = _file_lock(path)
        lock.acquire(timeout=0)
    except Exception as error:
        raise WorkLockUnavailableError(
            "Cannot acquire daemon database work lock"
        ) from error
    try:
        yield
    finally:
        try:
            lock.release()
        except Exception as error:
            raise WorkLockUnavailableError(
                "Cannot release daemon database work lock"
            ) from error
