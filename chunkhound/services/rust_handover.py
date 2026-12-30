"""Protect the database handover for bulk indexing and realtime Rust batches.

DuckDB permits a single writer. The native run opens its own connection before
parsing to compute the incremental diff, so Python must release both of its
connections first or risk a lock error or corruption that surfaces on reopen.
The lazy parse pool starts workers only in the parse phase or reuses workers
still in its idle window. Starting after release also avoids inheriting a live
connection if workers are forked.

The daemon's work lock covers the ownership flag and the entire native run;
shutdown or daemon replacement must not interrupt a native write. Python
reconnects after leaving that lock, unless the release was never attempted.
A separate per-provider exclusion spans the reconnect and also protects folder
reads, which use the provider's synchronous database executor.
"""

import asyncio
import threading
import weakref
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from loguru import logger

from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
)
from chunkhound.utils import work_lock

_POLL_SECONDS = 0.05


class _ProviderExclusion:
    """Guard admission and give priority to already waiting bulk scans."""

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.held = False
        self.bulk_waiters = 0

    @contextmanager
    def bulk_waiter(self) -> Iterator[None]:
        """Publish bulk interest until admission or cancellation."""
        with self.changed:
            self.bulk_waiters += 1
        try:
            yield
        finally:
            with self.changed:
                self.bulk_waiters -= 1
                self.changed.notify_all()

    def release(self, admission: RealtimeDatabaseAdmission | None = None) -> None:
        """Give up ownership and wake waiting workers."""
        with self.changed:
            self.held = False
            if admission is not None:
                admission._release()
            self.changed.notify_all()


class RealtimeDatabaseAdmission:
    """Linearize a consumer's shutdown against taking database ownership."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._owned = False

    def close(self) -> None:
        """Refuse later owners before requesting the native stop."""
        with self._lock:
            self._closed = True

    @property
    def closed(self) -> bool:
        """Report whether the consumer refuses new database ownership."""
        with self._lock:
            return self._closed

    @property
    def owned(self) -> bool:
        """Report whether shutdown must wait for this consumer's database work."""
        with self._lock:
            return self._owned

    def _try_take(self) -> bool:
        """Register ownership while the provider exclusion is locked and free."""
        with self._lock:
            if self._closed:
                return False
            self._owned = True
            return True

    def _release(self) -> None:
        """Forget ownership only after all database work has ended."""
        with self._lock:
            self._owned = False


# Key by identity rather than by provider equality. A weakref callback may run
# during another registry lookup on the same thread.
_registry_lock = threading.RLock()
_exclusions: dict[int, tuple[weakref.ReferenceType[Any], _ProviderExclusion]] = {}


def _exclusion_for(db: Any) -> _ProviderExclusion:
    """Find the exclusion without keeping the database provider alive."""
    key = id(db)

    def forget(ref: weakref.ReferenceType[Any]) -> None:
        with _registry_lock:
            current = _exclusions.get(key)
            if current is not None and current[0] is ref:
                del _exclusions[key]

    with _registry_lock:
        current = _exclusions.get(key)
        if current is not None and current[0]() is db:
            return current[1]
        exclusion = _ProviderExclusion()
        _exclusions[key] = (weakref.ref(db, forget), exclusion)
        return exclusion


@asynccontextmanager
async def rust_bulk_database_handover(db: Any) -> AsyncIterator[None]:
    """Wait asynchronously before handing the database to a bulk run."""
    exclusion = _exclusion_for(db)
    admitted = False
    try:
        with exclusion.bulk_waiter():
            while not admitted:
                with exclusion.changed:
                    if not exclusion.held:
                        exclusion.held = admitted = True
                if not admitted:
                    await asyncio.sleep(_POLL_SECONDS)
        with _native_handover(db):
            yield
    finally:
        if admitted:
            exclusion.release()


@contextmanager
def realtime_database_access(
    db: Any,
    stopping: Callable[[], bool] | None = None,
    *,
    admission: RealtimeDatabaseAdmission | None = None,
) -> Iterator[bool]:
    """Hold exclusive database access on a worker thread unless stopped.

    The compaction query only reads an event. Folder reads must take place
    after leaving the condition lock, but before giving up ownership, so a
    bulk scan can poll without blocking on the database executor.
    """
    exclusion = _exclusion_for(db)
    wait_for_compaction = stopping is not None or admission is not None
    admitted = False
    try:
        while not admitted:
            closed = admission is not None and admission.closed
            if closed or (stopping is not None and stopping()):
                yield False
                return
            with exclusion.changed:
                can_take = (
                    not exclusion.bulk_waiters
                    and not exclusion.held
                    and (not wait_for_compaction or not db.is_compaction_in_progress())
                )
                if can_take and (admission is None or admission._try_take()):
                    exclusion.held = admitted = True
                else:
                    exclusion.changed.wait(_POLL_SECONDS)

        yield stopping is None or not stopping()
    finally:
        if admitted:
            exclusion.release(admission)


@contextmanager
def rust_database_handover(
    db: Any | None,
    stopping: Callable[[], bool] | None = None,
    *,
    admission: RealtimeDatabaseAdmission | None = None,
) -> Iterator[bool]:
    """Wait on a worker thread and hand the database to native work if admitted."""
    if db is None:
        with _native_handover(db):
            yield True
        return

    with realtime_database_access(db, stopping, admission=admission) as admitted:
        if admitted and (admission is None or not admission.closed):
            with _native_handover(db):
                yield True
            return
    yield False


@contextmanager
def _native_handover(db: Any | None) -> Iterator[None]:
    """Hand the database to native work and restore Python access on exit.

    Do not gate on the connection manager's status: the serial executor has an
    independent thread-local connection, and a prior partial release can leave
    them out of sync. The release handles already-closed connections, so it is
    safe to invoke even if the manager is disconnected.
    """
    if db is None:
        with work_lock.hold():
            yield
        return

    release_attempted = False
    cancelled = False
    try:
        with work_lock.hold():
            # Publish ownership before the seconds-long CHECKPOINT in release.
            # Otherwise a concurrent operation can pass the guard, queue behind
            # the disconnect, and reopen a connection as Rust starts writing,
            # causing a single-writer lock error.
            db.set_rust_pipeline_in_progress(True)
            try:
                # Compaction may have started since the caller's precheck.
                # Neither release nor reconnect may touch its connections.
                if db.is_compaction_in_progress():
                    raise DatabaseCompactionInProgressError(
                        "Database compaction in progress"
                    )
                # If release only partly closes the connections, leave Rust out
                # and restore Python access through the still-live executor.
                release_attempted = True
                db.release_for_rust_pipeline()
                yield
            finally:
                # Clear ownership even if Rust never took over. The guard would
                # otherwise reject concurrent work and our own trusted reconnect.
                db.set_rust_pipeline_in_progress(False)
    except BaseException as error:
        # Match the native cancellation by name, as the bridge does, so the
        # handover can also run without importing the compiled extension.
        cancelled = (
            isinstance(error, asyncio.CancelledError)
            or type(error).__name__ == "PipelineCancelledError"
        )
        raise
    finally:
        if release_attempted:
            try:
                db.connect()
            except Exception as error:
                if not cancelled:
                    raise
                logger.warning(
                    "Database reconnect failed after cancellation: {}", error
                )
