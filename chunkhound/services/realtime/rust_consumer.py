"""Rust realtime indexing consumer.

Wraps the native ``chunkhound_native.RustRealtimeConsumer`` for the daemon. With
``indexing.realtime_consumer = "rust"`` the producer routes events here instead
of the asyncio ``event_queue``; this class owns the worker's callbacks:

- ``_run_batch`` runs one batch (delete pass, then the changes) through the
  shared Rust pipeline run core, inside the same database handover the bulk
  path uses.
- ``_discover_folder`` reconciles a folder: the files on disk that need
  indexing, plus the database rows under the same prefix that are no longer on
  disk (deletes). The daemon passes
  ``RealtimeIndexingService._collect_supported_files`` here, so include rules,
  extension filters and symlink handling stay identical to the producer. When
  that discovery reports an incomplete scan (a walk/stat error was tolerated),
  the deletes are skipped and the discovered files are still indexed.

This is the default consumer since Milestone 4a: it is constructed unless
``indexing.realtime_consumer`` is ``"python"``. When the native extension
cannot be built, the service leaves ``rust_consumer`` as ``None`` and the
producer falls back to the Python queue path.
"""

import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loguru import logger

from chunkhound.core.utils.path_utils import get_relative_path_safe
from chunkhound.pipeline_bridge import run_rust_pipeline_sync
from chunkhound.providers.database.serial_executor import (
    DatabaseCompactionInProgressError,
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services.indexing_coordinator import DiscoveryResult
from chunkhound.services.rust_handover import (
    RealtimeDatabaseAdmission,
    realtime_database_access,
    rust_database_handover,
)

# Bound an ordinary stop caller's join, not the server's database drain.
DEFAULT_STOP_TIMEOUT_SECONDS = 5.0
_STOP_ACK_POLL_SECONDS = 0.01

# Fallbacks for the batch flush triggers, used only when the native
# extension is not importable (unit tests, source checkouts without a
# build). When it is importable, the defaults below are read from the
# native module's DEFAULT_MAX_FILES / DEFAULT_MAX_WAIT_SECONDS constants
# (src/realtime/types.rs) so the two sides cannot drift. The fallback
# literals must be kept in sync with those Rust constants.
_FALLBACK_DEFAULT_MAX_FILES = 100
_FALLBACK_DEFAULT_MAX_WAIT_SECONDS = 3.0


def _native_batch_defaults() -> tuple[int, float]:
    try:
        from chunkhound_native import (
            DEFAULT_MAX_FILES,
            DEFAULT_MAX_WAIT_SECONDS,
        )
    except Exception:  # noqa: BLE001 - extension absent; use fallbacks
        return _FALLBACK_DEFAULT_MAX_FILES, _FALLBACK_DEFAULT_MAX_WAIT_SECONDS
    return int(DEFAULT_MAX_FILES), float(DEFAULT_MAX_WAIT_SECONDS)


def _is_busy(error: Exception) -> bool:
    """Recognize a busy database so the native state machine backs off.

    Provider refusals share a base class. Native lease refusals reach the
    consumer directly for deletes and through the pipeline error for writes.
    """
    from chunkhound_native import DatabaseBusyError

    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, (DatabaseTemporarilyUnavailableError, DatabaseBusyError)):
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def _is_cancelled(error: Exception) -> bool:
    """True when the error is a shutdown cancellation, not a run failure.

    The native exception class is imported lazily so this module still imports
    without the compiled extension (the native consumer is built lazily in
    ``_build_native``).
    """
    from chunkhound_native import PipelineCancelledError

    return isinstance(error, PipelineCancelledError)


def _iso_from_epoch(seconds: Any) -> str | None:
    """Convert a Rust epoch-seconds timestamp to the status ISO8601 form."""
    if seconds is None:
        return None
    try:
        return (
            datetime.fromtimestamp(float(seconds), tz=UTC)
            .replace(microsecond=0)
            .isoformat()
        )
    except (TypeError, ValueError, OSError):
        return None


class RustRealtimeConsumer:
    """Thread-safe facade over the native consumer for the realtime service."""

    def __init__(
        self,
        *,
        services: Any,
        config: Any,
        project_root: Path,
        folder_discovery: Callable[[Path], DiscoveryResult] | None = None,
        resync_callback: Callable[[str, dict[str, Any] | None], None] | None = None,
        max_files: int | None = None,
        max_wait_seconds: float | None = None,
        poll_interval_seconds: float = 0.1,
        event_buffer_capacity: int | None = None,
        on_batch_completed: Callable[[dict[str, Any], str], None] | None = None,
    ) -> None:
        self._services = services
        self._config = config
        self._project_root = Path(project_root).resolve()
        self._folder_discovery = folder_discovery
        self._resync_callback = resync_callback
        default_max_files, default_max_wait = _native_batch_defaults()
        self._max_files = default_max_files if max_files is None else max_files
        self._max_wait_seconds = (
            default_max_wait if max_wait_seconds is None else max_wait_seconds
        )
        self._poll_interval_seconds = poll_interval_seconds
        self._event_buffer_capacity = event_buffer_capacity
        # Invoked (on the native worker thread) after each batch run with
        # the batch dict and its outcome string, so the service can maintain
        # the same file-tracking records (`wait_for_file_indexed` /
        # `wait_for_file_removed`) the Python consumer maintained.
        self._on_batch_completed = on_batch_completed
        self._native: Any | None = None
        self._lock = threading.Lock()
        self._database_admission = RealtimeDatabaseAdmission()
        self._stop_thread: threading.Thread | None = None
        self._stop_started = threading.Event()
        self._stop_confirmed = threading.Event()
        # True during the native run and reconnect, not while waiting for the
        # database. Surfaced in the status snapshot as the `releasing` state.
        self._holding = False

    # ── lifecycle ───────────────────────────────────────────────────

    def start(self) -> None:
        """Build and start the native consumer + its worker thread."""
        with self._lock:
            if self._database_admission.closed:
                return
            if self._native is None:
                self._native = self._build_native()
            self._native.start()

    def request_stop(self) -> None:
        """Start one native stop without waiting for the worker to join."""
        with self._lock:
            self._database_admission.close()
            if self._stop_thread is not None:
                return
            native = self._native
            if native is None:
                self._stop_confirmed.set()
                self._stop_started.set()
                return
            thread = threading.Thread(
                target=self._stop_native,
                args=(native,),
                name="rust-consumer-stop",
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError as error:
                failure = error
            else:
                self._stop_thread = thread
                self._stop_started.set()
                return
        logger.warning("Could not start the realtime Rust consumer stop: {}", failure)

    def _stop_native(self, native: Any) -> None:
        """Join the native worker off the caller's thread."""
        try:
            native.stop()
        except Exception as error:  # pragma: no cover - defensive
            logger.warning(f"realtime rust consumer stop failed: {error}")
        else:
            self._stop_confirmed.set()

    def _stopping(self) -> bool:
        """Confirm native stop before a callback returns a clean cancellation.

        Only wait outside database ownership. If launching the stop thread
        failed, admission is already closed and the callback can wait for a
        retry without delaying the database drain. Once launched, observe the
        native stopping flag rather than the join, which needs this callback.
        """
        if not self._database_admission.closed:
            return False
        self._stop_started.wait()
        with self._lock:
            native = self._native
        while not self._stop_confirmed.is_set():
            if native is None or native.status()["stopped"]:
                self._stop_confirmed.set()
                break
            self._stop_confirmed.wait(_STOP_ACK_POLL_SECONDS)
        return True

    def _check_stopping(self) -> None:
        """Unwind database ownership before waiting for native cancellation."""
        if self._database_admission.closed:
            from chunkhound_native import PipelineCancelledError

            raise PipelineCancelledError("Realtime Rust consumer is stopping")

    @property
    def owns_database(self) -> bool:
        """Report ownership from admission through release or reconnect."""
        return self._database_admission.owned

    @property
    def stop_finished(self) -> bool:
        """Report whether the stop and native worker join have completed."""
        with self._lock:
            thread = self._stop_thread
        return self._stop_confirmed.is_set() and (
            thread is None or not thread.is_alive()
        )

    def stop(self, timeout: float | None = None) -> bool:
        """Request a stop and wait only within the caller's join budget."""
        self.request_stop()
        with self._lock:
            thread = self._stop_thread
        if thread is None:
            return self.stop_finished
        wait_seconds = (
            DEFAULT_STOP_TIMEOUT_SECONDS if timeout is None else max(timeout, 0.0)
        )
        thread.join(wait_seconds)
        if not thread.is_alive():
            return self.stop_finished
        logger.warning(
            "realtime rust consumer stop did not join the worker within "
            f"{wait_seconds:.1f}s; the worker will exit after its cancelled "
            "batch unwinds"
        )
        return False

    def submit_event(
        self, event_type: str, path: Path | str
    ) -> tuple[bool, str | None]:
        """Hand one producer event to the native buffer (thread-safe)."""
        with self._lock:
            native = self._native
            if self._database_admission.closed:
                return (False, "stopped")
        if native is None:
            return (False, "not_started")
        accepted, reason = native.submit_event(str(event_type), str(path))
        return (bool(accepted), reason)

    def status(self) -> dict[str, Any]:
        """Compact status snapshot for ``daemon_status``.

        The native snapshot carries the derived activity state
        (``idle``/``collecting``/``running``/``stopped``); while this batch holds
        the database for a Rust run the state is reported as ``releasing`` so the
        daemon shows the run rather than a bare queue size.
        """
        with self._lock:
            native = self._native
        if native is None:
            return {"state": "uninitialized"}
        snapshot = dict(native.status())
        # Epoch-second timestamps from the native snapshot become ISO8601,
        # matching the rest of the health snapshot's timestamp fields.
        for key in ("last_batch_started_at", "next_flush_at"):
            if key in snapshot:
                snapshot[key] = _iso_from_epoch(snapshot.get(key))
        overflow = snapshot.get("overflow")
        if isinstance(overflow, dict):
            overflow = dict(overflow)
            overflow["last_started_at"] = _iso_from_epoch(
                overflow.get("last_started_at")
            )
            overflow["last_cleared_at"] = _iso_from_epoch(
                overflow.get("last_cleared_at")
            )
            snapshot["overflow"] = overflow
        if self._holding and self.owns_database:
            snapshot["state"] = "releasing"
        return snapshot

    def complete_overflow_burst(self, success: bool) -> None:
        """Complete the native overflow burst after a resync finishes."""
        with self._lock:
            native = self._native
        if native is not None:
            native.complete_overflow_burst(bool(success))

    def _build_native(self) -> Any:
        from chunkhound_native import RustRealtimeConsumer as _NativeConsumer

        return _NativeConsumer(
            self._run_batch,
            folder_discovery=(
                self._discover_folder if self._folder_discovery is not None else None
            ),
            resync_callback=(
                self._on_native_resync if self._resync_callback is not None else None
            ),
            max_files=self._max_files,
            max_wait_seconds=self._max_wait_seconds,
            poll_interval_seconds=self._poll_interval_seconds,
            event_buffer_capacity=self._event_buffer_capacity,
        )

    # ── callbacks ───────────────────────────────────────────────────

    def _on_native_resync(self, request: dict[str, Any]) -> None:
        """Forward one native resync request to the service callback.

        Native overflow details use the same shape the Python consumer puts on
        a resync request, so the daemon's existing coalescing, retries and
        status fields work unchanged for the Rust consumer.
        """
        callback = self._resync_callback
        if callback is None:
            return
        reason = str(request.get("reason") or "event_queue_overflow")
        details = {
            "event_type": request.get("sample_event"),
            "file_path": request.get("sample_path"),
            "drop_reason": "queue_full",
            "overflow_burst": request.get("overflow_burst"),
            "dropped_events": request.get("dropped_events"),
        }
        callback(reason, details)

    def _run_batch(self, batch: dict[str, Any]) -> str | dict[str, Any]:
        result = self._execute_batch(batch)
        outcome = result.get("outcome") if isinstance(result, dict) else result
        callback = self._on_batch_completed
        if callback is not None:
            try:
                callback(batch, str(outcome))
            except Exception as error:
                # Warning, not debug: a broken callback silently breaks
                # wait_for_file_indexed / wait_for_file_removed parity, and
                # that must be visible in daemon logs.
                logger.warning(f"realtime rust consumer batch callback failed: {error}")
        return result

    def _execute_batch(self, batch: dict[str, Any]) -> str | dict[str, Any]:
        """Run one batch and return its outcome or an error dictionary.

        The outcome is ``"done"``, ``"database_busy"``, ``"failed"``, or
        ``"cancelled"``. The caller is the native worker thread; it holds the
        GIL, and the shared pipeline run core releases it internally, so a long
        run does not block the daemon. While the batch holds the database the
        consumer reports ``releasing``, and each pipeline phase is fed to the
        provider so a long healthy run still shows a database-hold heartbeat.

        A pipeline exception is returned as ``{"outcome": ..., "error": ...}``
        so the native runtime retains the underlying failure in its status
        ``last_error`` instead of reporting a bare ``failed``.
        """
        if self._stopping():
            return "cancelled"

        provider = self._services.provider
        files_to_change = [Path(p) for p in batch.get("files_to_change", [])]
        # Delete paths may arrive either as absolute event paths or as relative
        # database keys (folder reconciliation); normalize to the relative key
        # the database stores. Directory deletes are prefixes, not exact rows.
        files_to_delete = [
            key
            for p in batch.get("files_to_delete", [])
            if (key := self._relative_key(p))
        ]
        dir_prefixes = [
            key
            for p in batch.get("dirs_to_delete", [])
            if (key := self._relative_key(p))
        ]
        # The native runtime hands in one single-use cancellation token per run
        # so a daemon `stop()` aborts this run mid-flight instead of blocking
        # the worker join.
        cancellation_token = batch.get("cancellation_token")
        stats: dict[str, Any] = {}
        try:
            with rust_database_handover(
                provider, admission=self._database_admission
            ) as admitted:
                if not admitted:
                    self._stopping()
                    return "cancelled"
                self._holding = True
                self._check_stopping()
                if files_to_delete or dir_prefixes:
                    # A native delete entry point: Python's DB is released for
                    # the whole handover window, so the provider cannot delete
                    # paths here. Runs under the same native lease as the run.
                    from chunkhound_native import delete_paths as _delete_paths

                    _delete_paths(
                        str(provider.db_path),
                        files_to_delete,
                        dir_prefixes,
                        cancellation_token,
                    )
                    self._check_stopping()
                if files_to_change:
                    stats = run_rust_pipeline_sync(
                        [(path, None) for path in files_to_change],
                        db_path=Path(str(provider.db_path)),
                        project_root=self._project_root,
                        cleanup_scope=None,
                        force_reindex=False,
                        skip_embeddings=self._skip_embeddings(),
                        # Deletes are computed by expansion and executed once
                        # above; per-chunk cleanup must not fight that.
                        do_cleanup=False,
                        # Leave chunk diff off (issue 348): matching trimmed code
                        # and position can keep stale symbols, languages, embedding
                        # context or vectors, and never retries missing vectors.
                        config=self._config,
                        progress_callback=self._record_progress,
                        cancellation_token=cancellation_token,
                    )
        except Exception as error:  # noqa: BLE001 - mapped to a core outcome
            if _is_cancelled(error):
                # Wait after reconnect, not while owning the database. Rust
                # only accepts a clean cancellation once its stop is set.
                self._stopping()
                return "cancelled"
            logger.debug(f"realtime rust consumer batch failed: {error}")
            outcome = "database_busy" if _is_busy(error) else "failed"
            message = str(error) or type(error).__name__
            return {"outcome": outcome, "error": message}
        finally:
            self._holding = False
        disk_error = None
        for entry in stats.get("errors", []):
            if entry.get("disk_limit_exceeded"):
                disk_error = str(entry["error"])
            else:
                logger.debug("Realtime Rust pipeline reported: {}", entry)
        if disk_error is not None:
            return {"outcome": "failed", "error": disk_error}
        return "done"

    def _record_progress(
        self, phase: str, current: int = 0, total: int = 0, chunks: int = 0
    ) -> None:
        """Report live counts and distinguish a healthy batch from a stalled hold."""
        provider = self._services.provider
        note = getattr(provider, "note_rust_pipeline_progress", None)
        if note is None:
            return
        try:
            note(phase, current, total, chunks)
        except Exception:  # pragma: no cover - defensive; never fail a batch
            pass

    def _discover_folder(self, directory: str) -> dict[str, list[str]]:
        """Reconcile one folder: on-disk files to index, plus rows to delete.

        Files on disk come from the daemon's existing folder discovery (so
        filtering rules cannot drift). Deletes are the database rows under the
        same prefix that are no longer on disk — the rename/delete-then-create
        case the ordering-agnostic reconcile removes — but only when discovery
        was complete. A suppressed walk/read error makes the listing partial
        (``DiscoveryResult.incomplete``), and treating that subset as
        authoritative would delete rows that were merely unreadable; in that
        case the discovered files are still returned for indexing with no
        deletes.
        """
        # Native maps any exception from expansion to Failed even on stop.
        # Return no work instead. A folder-only batch can then finish as Done;
        # any remaining changes/deletes pass through the cancellable runner.
        if self._stopping():
            return {"files": [], "deletes": []}

        dir_path = Path(directory)
        files: list[str] = []
        incomplete = False
        if self._folder_discovery is not None:
            try:
                discovered = self._folder_discovery(dir_path)
            except Exception as error:
                if self._stopping():
                    return {"files": [], "deletes": []}
                # A real discovery failure must not schedule any deletes.
                logger.warning(
                    f"realtime rust consumer folder discovery failed for {dir_path}: "
                    f"{error}"
                )
                raise
            files = [str(p) for p in discovered]
            # The annotation is DiscoveryResult; tolerate a plain list from a
            # legacy caller/test without dynamic getattr fallback.
            discovered_result: DiscoveryResult | list[Path] = discovered
            incomplete = (
                discovered_result.incomplete
                if isinstance(discovered_result, DiscoveryResult)
                else False
            )

        if self._stopping():
            return {"files": [], "deletes": []}
        if incomplete:
            logger.warning(
                f"realtime rust consumer skipping deletes for {dir_path}: "
                "folder discovery was incomplete"
            )
            return {"files": files, "deletes": []}

        on_disk_keys = {
            key for f in files if (key := self._relative_key(f)) is not None
        }
        prefix = self._relative_key(dir_path)
        if prefix is None:
            return {"files": files, "deletes": []}

        while True:
            try:
                indexed = self._read_folder_rows(prefix)
            except DatabaseCompactionInProgressError:
                # Compaction can start after admission. Retry without turning
                # the provider's read refusal into a native batch failure.
                continue
            except Exception as error:  # pragma: no cover - defensive
                if self._stopping():
                    return {"files": [], "deletes": []}
                logger.warning(
                    f"realtime rust consumer folder reconcile failed for "
                    f"{dir_path}: {error}"
                )
                raise
            break

        if self._stopping() or indexed is None:
            return {"files": [], "deletes": []}
        return {
            "files": files,
            "deletes": [path for path in indexed if path not in on_disk_keys],
        }

    def _read_folder_rows(self, prefix: str) -> list[str] | None:
        """Read indexed paths while owning the database, or decline at shutdown."""
        provider = self._services.provider
        with realtime_database_access(
            provider, admission=self._database_admission
        ) as admitted:
            if not admitted or self._database_admission.closed:
                return None
            rows: list[str] = provider.list_file_paths_under_directory(prefix)
            return rows

    def _relative_key(self, path: Path | str) -> str | None:
        """Return the database-relative key for a path, or None outside the root.

        Absolute paths (producer events) are made relative with the symlink-
        aware helper. Already-relative keys (folder reconciliation results) are
        accepted as-is after rejecting parent traversal.
        """
        path_obj = Path(path)
        if not path_obj.is_absolute():
            if ".." in path_obj.parts:
                return None
            key = path_obj.as_posix()
            return key if key not in ("", ".") else None
        try:
            return get_relative_path_safe(path_obj, self._project_root).as_posix()
        except ValueError:
            return None

    def _skip_embeddings(self) -> bool:
        config = self._config
        disabled = (
            config.embeddings_disabled
            if config and hasattr(config, "embeddings_disabled")
            else False
        )
        return bool(disabled)
