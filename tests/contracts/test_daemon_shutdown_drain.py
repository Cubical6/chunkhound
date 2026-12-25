"""Exercise daemon shutdown with real IPC and a file-backed index."""

import asyncio
import os
import signal
import sys
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from chunkhound.core.config.config import Config
from chunkhound.core.models import File
from chunkhound.core.types import FilePath, Language, Timestamp
from chunkhound.daemon import ipc
from chunkhound.daemon import server as daemon_server
from chunkhound.daemon.discovery import DaemonDiscovery
from chunkhound.daemon.server import ChunkHoundDaemon
from chunkhound.mcp_server.tools import tool_requires_db
from chunkhound.providers.database import serial_executor
from chunkhound.providers.database.duckdb import connection_manager
from chunkhound.providers.database.duckdb_provider import DuckDBProvider
from chunkhound.providers.database.serial_executor import (
    DatabaseTemporarilyUnavailableError,
)
from chunkhound.services.realtime.service import RealtimeIndexingService
from chunkhound.utils.duckdb_paths import duckdb_compaction_paths
from tests.contracts.test_pipeline_cancellation import parse_fixture

_TIMEOUT = 30.0
_REAL_CLEANUP_LIMIT = daemon_server._CLEANUP_TIMEOUT_SECONDS
_CLEANUP_LIMIT = 1.0
_CLIENT_CLOSE_LIMIT = 0.25
_SHUTDOWN_DEADLINE = _CLIENT_CLOSE_LIMIT + _CLEANUP_LIMIT + 2.0


@dataclass
class _ServingDaemon:
    """Keep the live server and its published database ownership together."""

    daemon: ChunkHoundDaemon
    run: asyncio.Task[None]
    discovery: DaemonDiscovery
    db: DuckDBProvider
    root: Path
    db_path: Path


class _WorkerHold:
    """Pause a database owner on its worker thread with a bounded release gate."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.timed_out = False
        self._loop = asyncio.get_running_loop()

    def block(self) -> None:
        """Announce ownership before blocking the worker."""
        self._loop.call_soon_threadsafe(self.entered.set)
        self.timed_out = not self.release.wait(_TIMEOUT)


async def _wait_until(condition: Callable[[], bool]) -> None:
    """Wait for a state change that has no event of its own."""
    async with asyncio.timeout(_TIMEOUT):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.fixture
async def serving_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_ServingDaemon]:
    monkeypatch.setenv("CHUNKHOUND_DAEMON_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("CHUNKHOUND_DAEMON_REGISTRY_DIR", str(tmp_path / "registry"))
    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 0)
    monkeypatch.setattr(daemon_server, "_CLEANUP_TIMEOUT_SECONDS", _CLEANUP_LIMIT)
    monkeypatch.setattr(
        daemon_server, "_CLIENT_CLOSE_TIMEOUT_SECONDS", _CLIENT_CLOSE_LIMIT
    )

    root = tmp_path / "project"
    db_path = root / ".chunkhound" / "chunks.db"
    db_path.parent.mkdir(parents=True)
    config = Config(
        target_dir=root,
        database={"path": str(db_path), "provider": "duckdb"},
        mcp={"realtime_indexing": False},
        indexing={"realtime_backend": "polling"},
        embeddings_disabled=True,
    )
    discovery = DaemonDiscovery(root)
    address = (
        "tcp:127.0.0.1:0" if sys.platform == "win32" else discovery.get_ipc_address()
    )
    daemon = ChunkHoundDaemon(config, args=None, socket_path=address, project_dir=root)
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    run = asyncio.create_task(daemon.run())
    db = None
    try:
        await _wait_until(
            lambda: run.done() or discovery.get_registry_entry_path().exists()
        )
        if run.done():
            run.result()
            pytest.fail("Daemon exited before publication")
        assert daemon.services is not None
        assert isinstance(daemon.services.provider, DuckDBProvider)
        db = daemon.services.provider
        assert daemon._deferred_start_task is not None
        await asyncio.wait_for(asyncio.shield(daemon._deferred_start_task), _TIMEOUT)
        assert db.is_connected
        yield _ServingDaemon(daemon, run, discovery, db, root, db_path)
    finally:
        daemon._shutdown_event.set()
        try:
            await asyncio.wait_for(asyncio.shield(run), _TIMEOUT)
        finally:
            if sys.platform != "win32":
                loop = asyncio.get_running_loop()
                for sig, previous in handlers.items():
                    loop.remove_signal_handler(sig)
                    if previous is not None:
                        signal.signal(sig, previous)
            if db is not None and db.is_connected:
                await asyncio.wait_for(asyncio.to_thread(db.close), _TIMEOUT)


def _request_shutdown(daemon: ChunkHoundDaemon) -> None:
    """Signal the serving process, or use the event on loops without signals."""
    if sys.platform == "win32":
        daemon._shutdown_event.set()
    else:
        signal.raise_signal(signal.SIGTERM)


@asynccontextmanager
async def _registered_client(
    serving: _ServingDaemon,
) -> AsyncIterator[tuple[asyncio.StreamReader, asyncio.StreamWriter]]:
    """Complete the real proxy handshake and keep the client open for shutdown."""
    lock = serving.discovery.read_lock()
    assert lock is not None and lock["auth_token"]
    reader, writer = await asyncio.wait_for(
        ipc.create_client(lock["socket_path"]), _TIMEOUT
    )
    try:
        ipc.write_frame(
            writer,
            {"type": "register", "pid": os.getpid(), "auth_token": lock["auth_token"]},
        )
        await asyncio.wait_for(writer.drain(), _TIMEOUT)
        reply = await asyncio.wait_for(ipc.read_frame(reader), _TIMEOUT)
        assert reply["type"] == "registered"
        yield reader, writer
    finally:
        writer.transport.abort()
        try:
            await asyncio.wait_for(writer.wait_closed(), _TIMEOUT)
        except ConnectionError:
            pass


async def _assert_publication_held(serving: _ServingDaemon) -> None:
    """Prove publication survives beyond the ordinary cleanup budget."""
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(serving.run), _CLEANUP_LIMIT + 0.25)
    lock = serving.discovery.read_lock()
    entry = serving.discovery.read_publication_file(
        serving.discovery.get_registry_entry_path()
    )
    assert lock is not None and lock["pid"] == os.getpid()
    assert entry is not None and entry["pid"] == os.getpid()


def _restore_cleanup_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give the database its normal close budget before reopening it."""
    monkeypatch.setattr(daemon_server, "_CLEANUP_TIMEOUT_SECONDS", _REAL_CLEANUP_LIMIT)


def _file_state(path: Path) -> tuple[int, int, int]:
    """Capture metadata because Windows refuses to read an open DuckDB file."""
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _assert_unpublished(serving: _ServingDaemon) -> None:
    """Verify both publications disappear when the daemon exits."""
    assert not serving.discovery.get_lock_path().exists()
    assert not serving.discovery.get_registry_entry_path().exists()


def _assert_index_rows(db_path: Path, expected: dict[str, str]) -> None:
    """Reopen the index without repair and verify the persisted files and chunks."""
    with duckdb.connect(str(db_path), read_only=True) as conn:
        assert conn.execute("SELECT path FROM files ORDER BY path").fetchall() == [
            (path,) for path in sorted(expected)
        ]
        chunks = conn.execute(
            "SELECT files.path, chunks.code FROM chunks JOIN files "
            "ON chunks.file_id = files.id ORDER BY files.path"
        ).fetchall()
        assert chunks == sorted(expected.items())


def _attach_realtime(serving: _ServingDaemon) -> RealtimeIndexingService:
    """Attach production resync dispatch without scheduling a startup scan."""
    daemon = serving.daemon
    assert daemon.services is not None
    realtime = RealtimeIndexingService(
        daemon.services, daemon.config, resync_callback=daemon._request_realtime_resync
    )
    daemon.realtime_indexing = realtime
    return realtime


async def test_shutdown_keeps_publication_until_python_compaction_finishes(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    realtime = _attach_realtime(serving)
    await asyncio.wait_for(realtime.start(serving.root), _TIMEOUT)
    db = serving.db
    db.execute_query(
        "INSERT INTO files (path, name) VALUES ('a.py', 'a'), ('b.py', 'b')"
    )
    db.execute_query(
        "INSERT INTO chunks (file_id, chunk_type, code) "
        "SELECT id, 'function', name FROM files"
    )
    hold = _WorkerHold()
    copy_data = db._compact_copy_data

    def blocked_copy(backup: Path, compacted: Path, state: dict[str, Any]) -> None:
        """Pause after the live database is moved aside but before copying it."""
        hold.block()
        copy_data(backup, compacted, state)

    monkeypatch.setattr(db, "_compact_copy_data", blocked_copy)
    compaction = asyncio.create_task(db.compact_database_async())
    try:
        await asyncio.wait_for(hold.entered.wait(), _TIMEOUT)
        assert duckdb_compaction_paths(serving.db_path).compact_backup.exists()
        assert not db.is_connected
        _request_shutdown(serving.daemon)
        await asyncio.wait_for(serving.daemon._shutdown_event.wait(), _TIMEOUT)
        await _assert_publication_held(serving)
        assert not await asyncio.wait_for(realtime.request_resync("late"), _TIMEOUT)
        status = realtime.health_snapshot()
        assert status["live_indexing_state"] != "degraded"
        assert status["last_error"] is None and status["last_warning"] is None
        resync = status["resync"]
        assert resync["request_count"] == resync["retry_count"] == 0
        assert not resync["needs_resync"] and not resync["retry_pending"]
    finally:
        _restore_cleanup_limit(monkeypatch)
        hold.release.set()
        assert await asyncio.wait_for(compaction, _TIMEOUT) > 0
    assert not hold.timed_out
    await asyncio.wait_for(asyncio.shield(serving.run), _TIMEOUT)
    assert serving.daemon._scan_generation == 0
    _assert_unpublished(serving)
    _assert_index_rows(serving.db_path, {"a.py": "a", "b.py": "b"})


async def test_shutdown_drains_cancelled_rust_resync_without_starting_another_scan(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    import chunkhound_native as native

    serving = serving_daemon
    expected = {"a.py": "def a():\n    return 1\n", "b.py": "def b():\n    return 2\n"}
    for path, code in expected.items():
        (serving.root / path).write_text(code, encoding="utf-8")
    realtime = _attach_realtime(serving)
    # Exclude polling writes so the resync is the only indexer of these files.
    monkeypatch.setattr(realtime, "_polling_snapshot", lambda _: ({}, 0, False))
    await asyncio.wait_for(realtime.start(serving.root), _TIMEOUT)
    hold = _WorkerHold()
    constructor = native.IndexingPipeline
    tokens: list[native.PipelineCancellationToken] = []

    def tracked_pipeline(config: dict[str, Any]) -> SimpleNamespace:
        """Pause the native writer with committed rows and a live database handle."""
        pipeline = constructor(config)

        def run(**kwargs: Any) -> Any:
            """Use fixture parse results while keeping the real native writer."""
            tokens.append(kwargs["cancellation_token"])
            progress = kwargs["progress_callback"]

            def track_progress(
                phase: str, current: int, total: int, chunks: int = 0
            ) -> None:
                """Stop the writer after it has committed the fixture's rows."""
                progress(phase, current, total, chunks)
                if phase == "write-data" and chunks == len(expected):
                    hold.block()

            kwargs.update(
                parse_batch_callback=parse_fixture, progress_callback=track_progress
            )
            return pipeline.run(**kwargs)

        return SimpleNamespace(run=run)

    monkeypatch.setattr(native, "IndexingPipeline", tracked_pipeline)
    try:
        assert await asyncio.wait_for(realtime.request_resync("fixture"), _TIMEOUT)
        await asyncio.wait_for(hold.entered.wait(), _TIMEOUT)
        assert not serving.db.is_connected
        assert not await asyncio.wait_for(
            realtime.request_resync("coalesced"), _TIMEOUT
        )
        _request_shutdown(serving.daemon)
        await _wait_until(tokens[0].is_cancelled)
        await _assert_publication_held(serving)
        before = realtime.health_snapshot()
        assert not await asyncio.wait_for(realtime.request_resync("late"), _TIMEOUT)
        after = realtime.health_snapshot()
        for field in ("resync", "service_state", "last_error", "last_warning"):
            assert after[field] == before[field]
    finally:
        _restore_cleanup_limit(monkeypatch)
        hold.release.set()
    assert not hold.timed_out
    await asyncio.wait_for(asyncio.shield(serving.run), _TIMEOUT)
    assert len(tokens) == 1
    assert serving.daemon._scan_generation == 1
    resync = realtime.health_snapshot()["resync"]
    assert resync["last_error"] is None
    assert resync["retry_count"] == 0 and not resync["retry_pending"]
    _assert_unpublished(serving)
    _assert_index_rows(serving.db_path, expected)


async def test_shutdown_drains_recovery_after_search_is_cancelled(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    db = serving.db
    db.execute_query(
        "INSERT INTO files (path, name) VALUES ('a.py', 'a'), ('b.py', 'b')"
    )
    db.execute_query(
        "INSERT INTO chunks (file_id, chunk_type, code) "
        "SELECT id, 'function', name FROM files"
    )
    db.release_for_rust_pipeline()
    backup = duckdb_compaction_paths(serving.db_path).compact_backup
    serving.db_path.rename(backup)

    loop = asyncio.get_running_loop()
    hold = _WorkerHold()
    finished = asyncio.Event()
    connect = db.connect
    promote = connection_manager._promote_recovery_candidate

    def observe_connect() -> None:
        """Signal actual thread completion independently of the search task."""
        try:
            connect()
        finally:
            loop.call_soon_threadsafe(finished.set)

    def blocked_promotion(src: Path, dst: Path, warning: str, *, context: str) -> None:
        """Pause real recovery before it moves either database file."""
        hold.block()
        promote(src, dst, warning, context=context)

    monkeypatch.setattr(db, "connect", observe_connect)
    monkeypatch.setattr(
        connection_manager, "_promote_recovery_candidate", blocked_promotion
    )
    assert tool_requires_db("search")
    caller = asyncio.create_task(serving.daemon.ensure_tool_services("search"))
    try:
        await asyncio.wait_for(hold.entered.wait(), _TIMEOUT)
        assert not db.is_connected and backup.exists() and not serving.db_path.exists()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, _TIMEOUT)
        _request_shutdown(serving.daemon)
        await asyncio.wait_for(serving.daemon._shutdown_event.wait(), _TIMEOUT)
        await _assert_publication_held(serving)
    finally:
        _restore_cleanup_limit(monkeypatch)
        hold.release.set()
        await asyncio.wait_for(finished.wait(), _TIMEOUT)
        await asyncio.wait_for(asyncio.gather(caller, return_exceptions=True), _TIMEOUT)
    assert not hold.timed_out
    await asyncio.wait_for(asyncio.shield(serving.run), _TIMEOUT)
    _assert_unpublished(serving)
    assert not backup.exists()
    _assert_index_rows(serving.db_path, {"a.py": "a", "b.py": "b"})


@pytest.mark.parametrize("shutdown", [True, False], ids=["shutdown", "retry"])
async def test_waiting_search_after_failed_connect(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    serving = serving_daemon
    db = serving.db
    db.release_for_rust_pipeline()
    hold = _WorkerHold()
    manager = db._connection_manager
    open_db = manager._connect_with_wal_validation
    attempts = 0

    def fail_first_open() -> None:
        """Hold and fail the first connect before DuckDB acquires its file lock."""
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            hold.block()
            raise RuntimeError("first open failed")
        open_db()

    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_errors: list[dict[str, Any]] = []

    def record_loop_error(
        _loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        """Collect errors reported for asynchronous work with no caller."""
        loop_errors.append(context)

    monkeypatch.setattr(manager, "_connect_with_wal_validation", fail_first_open)
    loop.set_exception_handler(record_loop_error)
    caller = asyncio.create_task(serving.daemon.ensure_tool_services("search"))
    callers = [caller]
    try:
        try:
            await asyncio.wait_for(hold.entered.wait(), _TIMEOUT)
            assert not db.is_connected
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(caller, _TIMEOUT)
            # Run the second request up to its wait before delivering the signal.
            waiter = asyncio.create_task(
                serving.daemon.ensure_tool_services("search"), eager_start=True
            )
            callers.append(waiter)
            assert not waiter.done()
            if shutdown:
                _request_shutdown(serving.daemon)
                await asyncio.wait_for(serving.daemon._shutdown_event.wait(), _TIMEOUT)
                await _assert_publication_held(serving)
        finally:
            hold.release.set()
            outcomes = await asyncio.wait_for(
                asyncio.gather(*callers, return_exceptions=True), _TIMEOUT
            )

        _, result = outcomes
        assert not hold.timed_out
        if shutdown:
            assert isinstance(result, DatabaseTemporarilyUnavailableError)
            assert attempts == 1
            await asyncio.wait_for(asyncio.shield(serving.run), _SHUTDOWN_DEADLINE)
            _assert_unpublished(serving)
        else:
            assert result is serving.daemon.services
            assert attempts == 2 and db.is_connected
        assert not loop_errors
    finally:
        loop.set_exception_handler(previous_handler)


async def test_shutdown_does_not_wait_for_extensions_after_open(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    db = serving.db
    db.release_for_rust_pipeline()
    hold = _WorkerHold()

    def stall_extensions() -> None:
        """Stand in for an extension installation that is stuck after open."""
        hold.block()
        raise RuntimeError("extension installation failed")

    monkeypatch.setattr(db._connection_manager, "_load_extensions", stall_extensions)
    caller = asyncio.create_task(serving.daemon.ensure_tool_services("search"))
    try:
        await asyncio.wait_for(hold.entered.wait(), _TIMEOUT)
        assert db.is_connected
        services = await asyncio.wait_for(
            serving.daemon.ensure_tool_services("search"), _SHUTDOWN_DEADLINE
        )
        assert services is serving.daemon.services
        _request_shutdown(serving.daemon)
        await asyncio.wait_for(asyncio.shield(serving.run), _SHUTDOWN_DEADLINE)
        _assert_unpublished(serving)
        assert not caller.done()
    finally:
        hold.release.set()
        with pytest.raises(RuntimeError, match="extension installation failed"):
            await asyncio.wait_for(caller, _TIMEOUT)
        close_future = serving.daemon._provider_close_future
        if close_future is not None:
            await asyncio.wait_for(asyncio.shield(close_future), _TIMEOUT)
    assert not hold.timed_out


async def test_resync_refusal_survives_realtime_start(
    serving_daemon: _ServingDaemon,
) -> None:
    serving = serving_daemon
    realtime = _attach_realtime(serving)
    realtime.refuse_new_resyncs()
    await asyncio.wait_for(realtime.start(serving.root), _TIMEOUT)

    assert not await asyncio.wait_for(realtime.request_resync("late startup"), _TIMEOUT)
    status = realtime.health_snapshot()
    assert status["service_state"] == "running"
    assert status["resync"]["request_count"] == 0


async def test_shutdown_closes_registered_idle_client(
    serving_daemon: _ServingDaemon,
) -> None:
    serving = serving_daemon
    async with _registered_client(serving) as (reader, _):
        _request_shutdown(serving.daemon)
        assert await asyncio.wait_for(reader.read(1), _SHUTDOWN_DEADLINE) == b""
        await asyncio.wait_for(asyncio.shield(serving.run), _SHUTDOWN_DEADLINE)
    _assert_unpublished(serving)


async def test_shutdown_aborts_unread_response(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    buffered = asyncio.Event()
    write_frame = ipc.write_frame

    async def serve_large_response(
        read: Callable[[], Awaitable[dict[str, Any] | None]],
        write: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """Send enough data to backpressure the IPC transport."""
        if await read() is not None:
            await write({"result": "x" * (20 * 1024 * 1024)})

    def observe_frame(writer: asyncio.StreamWriter, frame: dict[str, Any]) -> None:
        """Signal only when the response really is buffered on the server."""
        write_frame(writer, frame)
        if "result" in frame and writer.transport.get_write_buffer_size() > 0:
            buffered.set()

    monkeypatch.setattr(serving.daemon, "serve_connection", serve_large_response)
    monkeypatch.setattr(ipc, "write_frame", observe_frame)
    async with _registered_client(serving) as (_, writer):
        writer.transport.pause_reading()
        ipc.write_frame(writer, {"request": "large response"})
        await asyncio.wait_for(writer.drain(), _TIMEOUT)
        await asyncio.wait_for(buffered.wait(), _TIMEOUT)
        _request_shutdown(serving.daemon)
        await asyncio.wait_for(asyncio.shield(serving.run), _SHUTDOWN_DEADLINE)
    _assert_unpublished(serving)


async def test_non_native_scan_cancellation_cannot_extend_shutdown(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    loop = asyncio.get_running_loop()
    release = loop.create_future()
    started = asyncio.Event()
    cancelling = asyncio.Event()
    cleanup_finished = asyncio.Event()
    cleanup = serving.daemon.cleanup

    async def blocked_scan() -> None:
        """Model non-native scan finalization that cannot cancel immediately."""
        started.set()
        deadline = loop.time() + _TIMEOUT
        while not release.done():
            remaining = deadline - loop.time()
            assert remaining > 0, "Non-native scan was not released"
            try:
                await asyncio.wait({release}, timeout=remaining)
            except asyncio.CancelledError:
                cancelling.set()

    async def observe_cleanup() -> None:
        """Let test teardown join cleanup after releasing the hung work."""
        try:
            await cleanup()
        finally:
            cleanup_finished.set()

    monkeypatch.setattr(serving.daemon, "cleanup", observe_cleanup)
    scan = asyncio.create_task(blocked_scan())
    serving.daemon._scan_task = scan
    try:
        await asyncio.wait_for(started.wait(), _TIMEOUT)
        _request_shutdown(serving.daemon)
        await asyncio.wait_for(cancelling.wait(), _TIMEOUT)
        with pytest.raises(DatabaseTemporarilyUnavailableError):
            await asyncio.wait_for(serving.db.compact_database_async(), _TIMEOUT)
        await asyncio.wait_for(asyncio.shield(serving.run), _SHUTDOWN_DEADLINE)
        assert not scan.done()
        _assert_unpublished(serving)
    finally:
        release.set_result(None)
        await asyncio.wait_for(scan, _TIMEOUT)
        await asyncio.wait_for(asyncio.shield(serving.run), _TIMEOUT)
        await asyncio.wait_for(cleanup_finished.wait(), _TIMEOUT)


async def test_compaction_refusal_preserves_index_and_sampled_write(
    serving_daemon: _ServingDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    serving = serving_daemon
    db = serving.db
    paths = duckdb_compaction_paths(serving.db_path)
    artifacts = (paths.compact_backup, paths.compact_new)
    for artifact in artifacts:
        artifact.write_bytes(b"untouched")
    original = _file_state(serving.db_path)

    db.refuse_new_compactions()
    with pytest.raises(DatabaseTemporarilyUnavailableError):
        await asyncio.wait_for(db.compact_database_async(), _TIMEOUT)
    assert _file_state(serving.db_path) == original
    assert all(artifact.read_bytes() == b"untouched" for artifact in artifacts)

    sampled = threading.Event()

    def high_fragmentation(*_: Any) -> float:
        """Make the sampled check ask for compaction regardless of file size."""
        sampled.set()
        return 100.0

    monkeypatch.setattr(serial_executor, "COMPACT_SAMPLE_INTERVAL", 1)
    monkeypatch.setattr(db, "_executor_measure_fragmentation", high_fragmentation)
    file_id = await asyncio.wait_for(
        db.insert_file_async(
            File(
                path=FilePath("write.py"),
                mtime=Timestamp(0.0),
                language=Language.PYTHON,
                size_bytes=1,
            )
        ),
        _TIMEOUT,
    )
    assert sampled.is_set()
    assert db.execute_query("SELECT id, path FROM files") == [
        {"id": file_id, "path": "write.py"}
    ]
    assert all(artifact.read_bytes() == b"untouched" for artifact in artifacts)
